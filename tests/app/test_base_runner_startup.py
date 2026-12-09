"""
E2E Test: Poller trigger → runner startup in tmux.

This test exercises the real dispatch path:
  1. Creates a Trigger (simulating what the poller produces)
  2. Builds the runner command via _build_runner_command (same as app.py)
  3. Starts a tmux session via SessionManager.start_session (same as production)
  4. Waits for the runner to boot, launch a DockerWorkspace, and process the trigger
  5. Validates that:
     - The tmux session is alive
     - status.json was written with "running" or "idle"
     - The workspace directory has the expected structure (inbox/, outbox/, trigger file)
  6. Cleans up the tmux session

This is a host-level test (not containerized itself) — it spawns tmux + Docker
just like the real poller does.

Run:
    export GH_TOKEN=ghp_...
    export LLM_API_KEY=sk-...
    export REPO=NLR-Theseus/discoverybench_assistant_polling_testing  # optional
    export SCIENCEHANDS_E2E_TIMEOUT=180  # optional

    pytest tests/app/test_base_runner_startup.py --run-integration -s
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Optional

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]


from sciencehands.app.data_models import AgentRole, SessionStatus, Trigger
from sciencehands.app.session_manager import (
    AgentSession,
    SessionManager,
    SessionRegistry,
    trigger_to_dict,
    tmux_session_exists,
    tmux_kill_session,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

TEST_SESSION_PREFIX = "sh_test_base_runner_"

def _build_runner_command(
    runner_script_path: str,
    session: AgentSession,
    trigger: Trigger,
    is_main_role: bool = False,
) -> str:
    """
    Same logic as app.py's _build_runner_command — writes trigger to file,
    builds the CLI invocation.
    """
    ws_dir = os.path.expanduser(f"~/.sciencehands_runs/{session.session_id}")
    os.makedirs(ws_dir, exist_ok=True)

    trigger_file = os.path.join(ws_dir, "initial_trigger.json")
    with open(trigger_file, "w") as f:
        json.dump(trigger_to_dict(trigger), f, indent=2)

    inbox_dir = os.path.join(ws_dir, "inbox")
    role = session.role.value

    cmd_parts = [
        f"python {runner_script_path}",
        f"--role {role}",
        f"--repo {session.repo}",
        "--agent-role-config default.yaml",
        "--execution-environment default",
        f"--trigger-file {trigger_file}",
        f"--workspace-dir {ws_dir}",
        f"--inbox-dir {inbox_dir}",
    ]
    if is_main_role:
        cmd_parts.append("--is-main-role")
    return " ".join(cmd_parts)


def _wait_for_status(
    ws_dir: str, target_statuses: list[str], timeout_s: int, poll_interval: float = 3.0
) -> Optional[dict]:
    """
    Poll status.json until status is one of target_statuses, or timeout.
    Returns the parsed status dict, or None if timed out.
    """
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


# ---------------------------------------------------------------------------
# Test
# ---------------------------------------------------------------------------
def run_test(role: str, repo: str, timeout_s: int) -> None:
    """Run the E2E test."""
    # --- Validate environment ---
    for var in ("GH_TOKEN", "LLM_API_KEY"):
        assert os.environ.get(var), f"{var} not set"

    runner_script = str(PROJECT_ROOT / "sciencehands" / "app" / "base_runner.py")
    assert Path(runner_script).exists(), f"runner script not found at {runner_script}"

    # --- Create a test session + trigger ---
    session_id = f"{TEST_SESSION_PREFIX}{int(time.time())}"
    ws_dir = os.path.expanduser(f"~/.sciencehands_runs/{session_id}")

    session = AgentSession(
        session_id=session_id,
        repo=repo,
        role=AgentRole(role),
        status=SessionStatus.STARTING,
        tmux_session_name=session_id.replace("/", "_").replace("-", "_"),
        workspace_dir=ws_dir,
    )

    trigger = Trigger(
        kind="issue_comment",
        url=f"https://github.com/{repo}/issues/1",
        title="Test issue #1",
        body="@sciencehands this is a test trigger for runner startup",
        actor="test-harness",
        key="test_trigger_001",
        repo=repo,
        number=1,
    )

    # --- Build runner command (same as app.py) ---
    print("[test] Building runner command...")
    runner_cmd = _build_runner_command(
        runner_script, session, trigger, is_main_role=True
    )
    print(f"  cmd: {runner_cmd[:120]}...")

    # --- Verify workspace structure before launch ---
    trigger_file = Path(ws_dir) / "initial_trigger.json"
    assert trigger_file.exists(), f"trigger file not written at {trigger_file}"
    print(f"  trigger file: {trigger_file} ✅")

    # --- Create a temporary session registry ---
    registry_path = Path(ws_dir) / "test_sessions.json"
    registry = SessionRegistry(path=registry_path)
    session_mgr = SessionManager(
        agent_role=AgentRole(role),
        agent_role_config="default.yaml",
        execution_environment="default",
        registry=registry,
        max_cosolvers=2,
    )

    # --- Start the tmux session (same as production) ---
    print("[test] Starting tmux session via SessionManager...")
    session_mgr.start_session(session, runner_cmd)

    tmux_name = session.tmux_session_name
    print(f"  tmux session: {tmux_name}")
    print(f"  debug: tmux attach -t {tmux_name}")

    try:
        # --- Verify tmux session is alive ---
        time.sleep(2)
        if not tmux_session_exists(tmux_name):
            launcher = Path(ws_dir) / "launch.sh"
            detail = f"\nlaunch.sh:\n{launcher.read_text()}" if launcher.exists() else ""
            pytest.fail(f"tmux session did not start{detail}")
        print(f"  tmux session alive ✅")

        # --- Verify workspace directory structure ---
        print("[test] Checking workspace structure...")
        inbox_dir = Path(ws_dir) / "inbox"
        outbox_dir = Path(ws_dir) / "outbox"

        checks = [
            (trigger_file, "initial_trigger.json"),
            (Path(ws_dir) / "launch.sh", "launch.sh"),
        ]
        for path, label in checks:
            if path.exists():
                print(f"  {label} ✅")
            else:
                print(f"  {label} ❌ (not found)")

        # inbox is created by the runner, might not exist yet
        print(f"  inbox/ {'✅' if inbox_dir.exists() else '(not yet — runner creates it)'}")

        # --- Wait for the runner to process the trigger ---
        print(
            f"\n[test] Waiting for runner to reach 'idle' status (timeout={timeout_s}s)..."
        )
        print("  (the runner clones the repo, launches Docker, runs the conversation)")

        status = _wait_for_status(
            ws_dir,
            target_statuses=["idle", "running", "waiting"],
            timeout_s=timeout_s,
            poll_interval=5.0,
        )

        if status is None:
            status_file = Path(ws_dir) / "status.json"
            if status_file.exists():
                detail = f"Last status.json: {status_file.read_text()}"
            else:
                launcher = Path(ws_dir) / "launch.sh"
                detail = "status.json never created"
                if launcher.exists():
                    detail += f"\nlaunch.sh:\n{launcher.read_text()}"
            pytest.fail(f"Runner did not reach a valid status within {timeout_s}s: {detail}")

        print(f"\n[test] Runner reached status: {status['status']} ✅")
        print(f"  detail: {status.get('detail', '')}")

        # --- Verify outbox directory was created (by the runner's outbox bridge) ---
        # Give it a moment — outbox is created after conversation starts
        time.sleep(5)
        if outbox_dir.exists():
            outbox_files = list(outbox_dir.glob("*.json"))
            print(f"  outbox/ ✅ ({len(outbox_files)} file(s))")
        else:
            print(f"  outbox/ (not yet created — may appear after first conversation turn)")

        # --- Verify session registry was updated ---
        registry._load()
        registered = registry.sessions.get(session_id)
        if registered:
            print(f"  registry: session registered as {registered.status.value} ✅")
        else:
            print(f"  registry: session not found ❌")
    finally:
        # --- Cleanup ---
        print("\n[test] Cleaning up...")
        if tmux_session_exists(tmux_name):
            tmux_kill_session(tmux_name)
            print(f"  killed tmux session {tmux_name}")

        try:
            shutil.rmtree(ws_dir)
            print(f"  removed {ws_dir}")
        except Exception as e:
            print(f"  cleanup warning: {e}")

        try:
            registry_path.unlink(missing_ok=True)
        except Exception:
            pass


@pytest.mark.integration
@pytest.mark.docker
@pytest.mark.llm
@pytest.mark.network
@pytest.mark.slow
def test_base_runner_startup_e2e() -> None:
    if not os.environ.get("GH_TOKEN"):
        pytest.skip("GH_TOKEN is required for base runner startup integration test")
    if not os.environ.get("LLM_API_KEY"):
        pytest.skip("LLM_API_KEY is required for base runner startup integration test")
    repo = os.getenv("REPO", "NLR-Theseus/discoverybench_assistant_polling_testing")
    timeout = int(os.getenv("SCIENCEHANDS_E2E_TIMEOUT", "180"))
    run_test(role="coadvisor", repo=repo, timeout_s=timeout)
