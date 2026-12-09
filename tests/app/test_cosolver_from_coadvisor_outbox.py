#!/usr/bin/env python3
"""
E2E Test: Cosolver startup from coadvisor outbox action.

This test exercises the full inter-agent dispatch path:
  1. Manually registers a fake coadvisor session (no tmux needed for the coadvisor itself)
  2. Writes a `launch_cosolver` action JSON to the coadvisor's host outbox
  3. Calls scan_all_outboxes — verifies the action is picked up and consumed
  4. Routes to a cosolver and starts it in tmux via SessionManager.start_session
     (replicating what execute_actions / _execute_launch_cosolver would do)
  5. Waits for the cosolver runner (base_runner.py) to reach "idle" status after
     completing its initial conversation
  6. Waits for the cosolver's outbox bridge to copy a `message_coadvisor` action
     from the Docker container to the host workspace directory
  7. Validates the action schema
  8. Cleans up all tmux sessions and workspace directories

This is a host-level test — it spawns a real tmux session and Docker container
just like the production daemon does.

Run:
    export GH_TOKEN=ghp_...
    export LLM_API_KEY=sk-...
    export REPO=NLR-Theseus/empty-project-repo  # optional
    export SCIENCEHANDS_E2E_TIMEOUT=300  # optional

    pytest tests/app/test_cosolver_from_coadvisor_outbox.py --run-integration -s

Notes:
    * The coadvisor session is faked (registered in memory only, no tmux).
        What we are testing is the outbox scan -> cosolver launch -> message_coadvisor path.
    * The runner command is built with --role cosolver to match the current
        AgentRole.COSOLVER value used by the production runner command builder.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Optional

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]

from sciencehands.app.actions import scan_all_outboxes
from sciencehands.app.data_models import AgentRole, AgentSession, SessionStatus, Trigger
from sciencehands.app.session_manager import (
    SessionManager,
    SessionRegistry,
    trigger_to_dict,
    tmux_session_exists,
    tmux_kill_session,
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

TEST_SESSION_PREFIX = "sh_test_cosolver_outbox_"

# Simple task that the cosolver can complete without needing a real dataset.
# It must explore the repo, do something minimal, and write message_coadvisor.
COSOLVER_TASK = (
    "List the files present in the repository root directory. "
    "Write a one-sentence summary of what the repository contains. "
    "Then notify the Coadvisor with your findings using the message_coadvisor tool."
)


# ---------------------------------------------------------------------------
# Helpers (shared pattern with test_base_runner_startup.py)
# ---------------------------------------------------------------------------


def _wait_for_status(
    ws_dir: str, target_statuses: list[str], timeout_s: int, poll_interval: float = 5.0
) -> Optional[dict]:
    """Poll status.json until status is in target_statuses, or timeout."""
    status_file = Path(ws_dir) / "status.json"
    start = time.time()
    last_status = None

    while time.time() - start < timeout_s:
        if status_file.exists():
            try:
                data = json.loads(status_file.read_text())
                current = data.get("status")
                if current != last_status:
                    elapsed = int(time.time() - start)
                    print(
                        f"  [{elapsed}s] status: {current} — {data.get('detail', '')}"
                    )
                    last_status = current
                if current in target_statuses:
                    return data
            except (json.JSONDecodeError, OSError):
                pass
        time.sleep(poll_interval)

    return None


def _wait_for_message_coadvisor(
    ws_dir: str, timeout_s: int = 90, poll_interval: float = 5.0
) -> Optional[dict]:
    """
    Poll the host outbox directory for a message_coadvisor action file.

    The runner bridges outbox files from inside Docker to the host workspace
    each cycle.  We wait up to timeout_s seconds after the cosolver reports idle.
    """
    outbox_dir = Path(ws_dir) / "outbox"
    start = time.time()
    checked_files: set[str] = set()

    while time.time() - start < timeout_s:
        if outbox_dir.exists():
            candidates = sorted(outbox_dir.glob("action_*.json"))
            # Also check processed/
            processed_dir = outbox_dir / "processed"
            if processed_dir.exists():
                candidates += sorted(processed_dir.glob("action_*.json"))

            for fpath in candidates:
                if fpath.name in checked_files:
                    continue
                checked_files.add(fpath.name)
                try:
                    data = json.loads(fpath.read_text())
                    if data.get("action") == "message_coadvisor":
                        elapsed = int(time.time() - start)
                        print(f"  [{elapsed}s] found message_coadvisor in {fpath.name}")
                        return data
                except (json.JSONDecodeError, OSError):
                    pass

        time.sleep(poll_interval)

    return None


def _extract_issue_number(issue_url: str) -> Optional[int]:
    """Return issue number parsed from a GitHub issue URL, if present."""
    match = re.search(r"/issues/(\d+)(?:$|[/?#])", issue_url)
    if not match:
        return None
    return int(match.group(1))


def _build_cosolver_runner_command(
    runner_script: str, session: AgentSession, trigger: Trigger, task_description: str
) -> str:
    """
    Build the base_runner.py command for a cosolver session.

    Uses --role cosolver to match AgentRole.COSOLVER.
    Writes trigger and task description to files to avoid shell quoting issues.
    """
    ws_dir = os.path.expanduser(f"~/.sciencehands_runs/{session.session_id}")
    os.makedirs(ws_dir, exist_ok=True)

    trigger_file = os.path.join(ws_dir, "initial_trigger.json")
    with open(trigger_file, "w") as f:
        json.dump(trigger_to_dict(trigger), f, indent=2)

    task_file = os.path.join(ws_dir, "task_description.txt")
    with open(task_file, "w") as f:
        f.write(task_description)

    inbox_dir = os.path.join(ws_dir, "inbox")

    cmd_parts = [
        f"python {runner_script}",
        "--role cosolver",
        f"--repo {session.repo}",
        "--execution-environment default",
        f"--trigger-file {trigger_file}",
        f"--workspace-dir {ws_dir}",
        f"--inbox-dir {inbox_dir}",
    ]  # not main role
    return " ".join(cmd_parts)


# ---------------------------------------------------------------------------
# Test
# ---------------------------------------------------------------------------


def run_test(repo: str, timeout_s: int) -> None:
    """Run the E2E test."""

    # --- Validate environment ---
    for var in ("GH_TOKEN", "LLM_API_KEY"):
        assert os.environ.get(var), f"{var} not set"

    runner_script = str(PROJECT_ROOT / "sciencehands" / "app" / "base_runner.py")
    assert Path(runner_script).exists(), f"runner script not found at {runner_script}"

    # --- Unique IDs for this test run ---
    ts = int(time.time())
    coadvisor_id = f"{TEST_SESSION_PREFIX}coadvisor_{ts}"
    cosolver_id = f"{TEST_SESSION_PREFIX}cosolver_{ts}"

    coadvisor_ws = os.path.expanduser(f"~/.sciencehands_runs/{coadvisor_id}")
    cosolver_ws = os.path.expanduser(f"~/.sciencehands_runs/{cosolver_id}")
    registry_path = Path(coadvisor_ws) / "test_registry.json"

    # --- Build registry and session manager ---
    os.makedirs(coadvisor_ws + "/outbox", exist_ok=True)
    registry = SessionRegistry(path=registry_path)
    session_mgr = SessionManager(registry=registry, max_cosolvers=2)

    # --- Register a fake coadvisor session (no tmux required) ---
    coadvisor = AgentSession(
        session_id=coadvisor_id,
        repo=repo,
        role=AgentRole.COADVISOR,
        status=SessionStatus.IDLE,
        tmux_session_name=coadvisor_id.replace("-", "_"),
        workspace_dir=coadvisor_ws,
    )
    registry.register(coadvisor)
    print(f"[test] registered fake coadvisor: {coadvisor_id}")

    # --- Write launch_cosolver action to coadvisor outbox ---
    action_ts = int(time.time() * 1000)
    action_file = Path(coadvisor_ws) / "outbox" / f"action_{action_ts}.json"
    action_payload = {
        "action": "launch_cosolver",
        "session_id": coadvisor_id,
        "payload": {
            "task_description": COSOLVER_TASK,
            "issue_url": f"https://github.com/{repo}/issues/1",
        },
        "timestamp": time.time(),
    }
    action_file.write_text(json.dumps(action_payload, indent=2))
    print(f"[test] wrote launch_cosolver action → {action_file.name}")

    # --- Scan outboxes: verify action is found and consumed ---
    print("[test] scanning coadvisor outbox...")
    actions = scan_all_outboxes(session_mgr)

    assert len(actions) == 1, f"expected 1 outbox action, got {len(actions)}"
    assert actions[0].action == "launch_cosolver"

    # Keep action validation aligned with test_coadvisor_write_to_outbox.py
    payload = actions[0].payload
    task_description = str(payload.get("task_description", "")).strip()
    issue_url = str(payload.get("issue_url", "")).strip()
    assert task_description, "launch_cosolver payload.task_description is missing or empty"
    assert issue_url, "launch_cosolver payload.issue_url is missing or empty"

    print(f"  action type: {actions[0].action} ✅")

    # Verify the action file was moved to processed/
    processed_path = Path(coadvisor_ws) / "outbox" / "processed" / action_file.name
    assert processed_path.exists(), "action file was not moved to processed/ after scan"
    print("  action file moved to processed/ ✅")

    # --- Route to cosolver and build session ---
    print("[test] routing launch_cosolver to a cosolver session...")
    action = actions[0]
    payload = action.payload
    issue_url = str(payload.get("issue_url", "")).strip()
    issue_number = payload.get("issue_number")
    if issue_number is None:
        issue_number = _extract_issue_number(issue_url)

    synthetic_trigger = Trigger(
        kind="cosolver_task",
        url=issue_url,
        title="Cosolver task: list repo contents",
        body=payload.get("task_description", ""),
        actor=f"coadvisor:{coadvisor_id}",
        key=f"cosolver_task_{action_ts}",
        repo=repo,
        number=issue_number,
    )

    decision = session_mgr.route_to_cosolver(synthetic_trigger)

    assert not decision.rejected_reason, f"route_to_cosolver rejected: {decision.rejected_reason}"
    assert decision.targets, "route_to_cosolver returned no targets"

    target = decision.targets[0]
    cosolver_session = target.session
    assert target.action == "create_and_send"

    # Force the session ID so we know the workspace path up front
    cosolver_session.session_id = cosolver_id
    cosolver_session.tmux_session_name = cosolver_id.replace("-", "_")
    print(f"  cosolver session: {cosolver_id}")

    # --- Build runner command and start tmux session ---
    print("[test] building cosolver runner command...")
    runner_cmd = _build_cosolver_runner_command(
        runner_script,
        cosolver_session,
        synthetic_trigger,
        task_description=payload.get("task_description", ""),
    )
    print(f"  cmd: {runner_cmd[:120]}...")

    print("[test] starting cosolver tmux session via SessionManager...")
    session_mgr.start_session(cosolver_session, runner_cmd)

    tmux_name = cosolver_session.tmux_session_name
    print(f"  tmux session: {tmux_name}")
    print(f"  debug: tmux attach -t {tmux_name}")

    try:
        # --- Verify tmux session is alive ---
        time.sleep(2)
        if not tmux_session_exists(tmux_name):
            launcher = Path(cosolver_ws) / "launch.sh"
            detail = f"\nlaunch.sh:\n{launcher.read_text()}" if launcher.exists() else ""
            pytest.fail(f"cosolver tmux session did not start{detail}")
        print("  tmux session alive ✅")

        # --- Verify trigger file and workspace structure ---
        trigger_file_path = Path(cosolver_ws) / "initial_trigger.json"
        task_file_path = Path(cosolver_ws) / "task_description.txt"

        for path, label in [
            (trigger_file_path, "initial_trigger.json"),
            (task_file_path, "task_description.txt"),
            (Path(cosolver_ws) / "launch.sh", "launch.sh"),
        ]:
            if path.exists():
                print(f"  {label} ✅")
            else:
                print(f"  {label} ❌ (not found at {path})")

        # --- Wait for cosolver to finish its initial conversation ---
        print(f"\n[test] waiting for cosolver to reach 'idle' (timeout={timeout_s}s)...")
        print("  (the runner clones the repo, launches Docker, runs the conversation)")

        status = _wait_for_status(
            cosolver_ws,
            target_statuses=["idle", "waiting"],
            timeout_s=timeout_s,
            poll_interval=5.0,
        )

        if status is None:
            status_file = Path(cosolver_ws) / "status.json"
            if status_file.exists():
                detail = f"last status.json: {status_file.read_text()}"
            else:
                launcher = Path(cosolver_ws) / "launch.sh"
                detail = "status.json never written"
                if launcher.exists():
                    detail += f"\nlaunch.sh:\n{launcher.read_text()}"
            pytest.fail(f"cosolver did not reach idle within {timeout_s}s: {detail}")

        print(f"\n[test] cosolver reached status: {status['status']} ✅")
        print(f"  detail: {status.get('detail', '')}")

        # --- Wait for message_coadvisor action in cosolver's host outbox ---
        print(
            "\n[test] waiting for message_coadvisor action in cosolver outbox (up to 90s)..."
        )
        notify_action = _wait_for_message_coadvisor(
            cosolver_ws, timeout_s=90, poll_interval=5.0
        )

        if notify_action is None:
            outbox_dir = Path(cosolver_ws) / "outbox"
            files = list(outbox_dir.rglob("*.json")) if outbox_dir.exists() else []
            pytest.fail(
                f"message_coadvisor action not found in cosolver outbox within 90s "
                f"(outbox files: {[str(f.relative_to(Path(cosolver_ws))) for f in files]})"
            )

        print("[test] validating message_coadvisor action schema...")
        assert notify_action.get("action") == "message_coadvisor"
        payload = notify_action.get("payload", {})
        assert str(payload.get("message", "")).strip(), "missing or empty payload.message"
        print(f"  message preview: {str(payload['message'])[:120]}...")
        print("  message_coadvisor action is valid ✅")

        # --- Verify cosolver is registered in registry ---
        registry._load()
        registered = registry.sessions.get(cosolver_id)
        if registered:
            print(f"  registry: cosolver registered as '{registered.status.value}' ✅")
        else:
            print("  registry: cosolver session not found in registry ❌")
    finally:
        # --- Cleanup ---
        print("\n[test] cleaning up...")
        if tmux_session_exists(tmux_name):
            tmux_kill_session(tmux_name)
            print(f"  killed tmux session {tmux_name}")

        for ws, label in [(coadvisor_ws, "coadvisor"), (cosolver_ws, "cosolver")]:
            try:
                shutil.rmtree(ws)
                print(f"  removed {label} workspace {ws}")
            except Exception as e:
                print(f"  cleanup warning ({label}): {e}")


@pytest.mark.integration
@pytest.mark.docker
@pytest.mark.llm
@pytest.mark.network
@pytest.mark.slow
def test_cosolver_from_coadvisor_outbox_e2e() -> None:
    if not os.environ.get("GH_TOKEN"):
        pytest.skip("GH_TOKEN is required for cosolver outbox integration test")
    if not os.environ.get("LLM_API_KEY"):
        pytest.skip("LLM_API_KEY is required for cosolver outbox integration test")

    repo = os.getenv("REPO", "NLR-Theseus/discoverybench_assistant_testing")
    timeout = int(os.getenv("SCIENCEHANDS_E2E_TIMEOUT", "300"))
    run_test(repo=repo, timeout_s=timeout)
