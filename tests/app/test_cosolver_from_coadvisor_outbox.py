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

Usage:
    export GH_TOKEN=ghp_...
    export LLM_API_KEY=sk-...

    python tests/app/test_cosolver_from_coadvisor_outbox.py \\
        --repo NLR-Theseus/empty-project-repo \\
        [--timeout 300]

Notes:
    * The coadvisor session is faked (registered in memory only, no tmux).
        What we are testing is the outbox scan -> cosolver launch -> message_coadvisor path.
    * The runner command is built with --role cosolver to match the current
        AgentRole.COSOLVER value used by the production runner command builder.
"""

from __future__ import annotations

import argparse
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


def run_test(repo: str, timeout_s: int) -> bool:
    """Run the E2E test.  Returns True if passed, False if failed."""

    # --- Validate environment ---
    for var in ("GH_TOKEN", "LLM_API_KEY"):
        if not os.environ.get(var):
            print(f"FAIL: {var} not set")
            return False

    runner_script = str(PROJECT_ROOT / "sciencehands" / "app" / "base_runner.py")
    if not Path(runner_script).exists():
        print(f"FAIL: runner script not found at {runner_script}")
        return False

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

    if len(actions) != 1:
        print(f"FAIL: expected 1 outbox action, got {len(actions)}")
        return False
    if actions[0].action != "launch_cosolver":
        print(f"FAIL: expected 'launch_cosolver', got '{actions[0].action}'")
        return False

    # Keep action validation aligned with test_coadvisor_write_to_outbox.py
    payload = actions[0].payload
    task_description = str(payload.get("task_description", "")).strip()
    issue_url = str(payload.get("issue_url", "")).strip()
    if not task_description:
        print("FAIL: launch_cosolver payload.task_description is missing or empty")
        return False
    if not issue_url:
        print("FAIL: launch_cosolver payload.issue_url is missing or empty")
        return False

    print(f"  action type: {actions[0].action} ✅")

    # Verify the action file was moved to processed/
    processed_path = Path(coadvisor_ws) / "outbox" / "processed" / action_file.name
    if not processed_path.exists():
        print("FAIL: action file was not moved to processed/ after scan")
        return False
    print(f"  action file moved to processed/ ✅")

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

    if decision.rejected_reason:
        print(f"FAIL: route_to_cosolver rejected: {decision.rejected_reason}")
        return False
    if not decision.targets:
        print("FAIL: route_to_cosolver returned no targets")
        return False

    target = decision.targets[0]
    cosolver_session = target.session
    if target.action != "create_and_send":
        print(f"FAIL: expected action='create_and_send', got '{target.action}'")
        return False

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
    try:
        session_mgr.start_session(cosolver_session, runner_cmd)
    except Exception as e:
        print(f"FAIL: start_session raised: {e}")
        return False

    tmux_name = cosolver_session.tmux_session_name
    print(f"  tmux session: {tmux_name}")
    print(f"  debug: tmux attach -t {tmux_name}")

    # --- Verify tmux session is alive ---
    time.sleep(2)
    if not tmux_session_exists(tmux_name):
        print("FAIL: cosolver tmux session did not start")
        launcher = Path(cosolver_ws) / "launch.sh"
        if launcher.exists():
            print(f"  launch.sh:\n{launcher.read_text()}")
        return False
    print(f"  tmux session alive ✅")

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
        print(f"\nFAIL: cosolver did not reach idle within {timeout_s}s")
        status_file = Path(cosolver_ws) / "status.json"
        if status_file.exists():
            print(f"  last status.json: {status_file.read_text()}")
        else:
            print("  status.json never written — runner may have crashed at startup")
            launcher = Path(cosolver_ws) / "launch.sh"
            if launcher.exists():
                print(f"\n  launch.sh:\n{launcher.read_text()}")
        return False

    print(f"\n[test] cosolver reached status: {status['status']} ✅")
    print(f"  detail: {status.get('detail', '')}")

    # --- Wait for message_coadvisor action in cosolver's host outbox ---
    # The runner's outbox bridge copies action files from Docker → host on each
    # event loop iteration (which runs after the initial conversation completes).
    print(
        "\n[test] waiting for message_coadvisor action in cosolver outbox (up to 90s)..."
    )
    notify_action = _wait_for_message_coadvisor(
        cosolver_ws, timeout_s=90, poll_interval=5.0
    )

    if notify_action is None:
        print("FAIL: message_coadvisor action not found in cosolver outbox within 90s")
        outbox_dir = Path(cosolver_ws) / "outbox"
        if outbox_dir.exists():
            files = list(outbox_dir.rglob("*.json"))
            print(f"  outbox contents ({len(files)} file(s)):")
            for f in files:
                print(f"    {f.relative_to(Path(cosolver_ws))}")
        else:
            print("  outbox/ directory never created")
        return False

    print("[test] validating message_coadvisor action schema...")
    errors = []
    if notify_action.get("action") != "message_coadvisor":
        errors.append(
            f"action field: expected 'message_coadvisor', got '{notify_action.get('action')}'"
        )

    payload = notify_action.get("payload", {})
    if "message" not in payload:
        errors.append("missing payload.message")
    elif not str(payload["message"]).strip():
        errors.append("payload.message is empty")
    else:
        preview = str(payload["message"])[:120]
        print(f"  message preview: {preview}...")

    if errors:
        print("FAIL: message_coadvisor schema validation errors:")
        for e in errors:
            print(f"  - {e}")
        return False

    print(f"  message_coadvisor action is valid ✅")

    # --- Verify cosolver is registered in registry ---
    registry._load()
    registered = registry.sessions.get(cosolver_id)
    if registered:
        print(f"  registry: cosolver registered as '{registered.status.value}' ✅")
    else:
        print(f"  registry: cosolver session not found in registry ❌")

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

    print("\n" + "=" * 60)
    print("PASS: Cosolver started from coadvisor outbox action and")
    print("      reported back with message_coadvisor")
    print("=" * 60)
    return True


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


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
    assert run_test(repo=repo, timeout_s=timeout)


def main() -> None:
    ap = argparse.ArgumentParser(
        description="E2E Test: Cosolver startup from coadvisor outbox action"
    )
    ap.add_argument(
        "--repo",
        default="NLR-Theseus/discoverybench_assistant_testing",
        help="GitHub repo in owner/repo format",
    )
    ap.add_argument(
        "--timeout",
        type=int,
        default=300,
        help="Max seconds to wait for cosolver to reach 'idle' (default: 300)",
    )
    args = ap.parse_args()

    print("=" * 60)
    print("E2E Test: Cosolver from coadvisor outbox action")
    print("=" * 60)
    print(f"  Repo:    {args.repo}")
    print(f"  Timeout: {args.timeout}s")
    print(f"  Runner:  {PROJECT_ROOT / 'sciencehands' / 'app' / 'base_runner.py'}")
    print(f"  Workspace: ~/.sciencehands_runs/{TEST_SESSION_PREFIX}*")
    print()

    passed = run_test(repo=args.repo, timeout_s=args.timeout)
    sys.exit(0 if passed else 1)


if __name__ == "__main__":
    main()
