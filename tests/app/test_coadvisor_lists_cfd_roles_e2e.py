#!/usr/bin/env python3
"""
E2E Test: Co-Advisor lists the CFD team's roles via the `list_available_roles`
tool call, after the CFD agent-team overlay has been unpacked.

This test exercises the full dispatch path (same as test_base_runner_startup.py):

  1. Restores any pre-existing team overlay via unpack_sciencehands.py --restore
     (so the test starts from a clean ScienceHands source tree).
  2. Builds a coadvisor runner command whose initial trigger instructs the
     agent to call `list_available_roles`. `SCIENCEHANDS_TEAM=SH_CFD_TEAM_0`
     is forwarded into the tmux session's environment so base_runner.py's
        daemon startup auto-install (`_maybe_auto_install_team`) unpacks the CFD team
     overlay before the conversation starts.
  3. Starts the tmux session via SessionManager.start_session (production path).
  4. Waits for the coadvisor's conversation turn to complete.
  5. Asserts a CFD-team identity class (e.g. `cfd_scientist_agent`) appears in
     the `list_available_roles` tool result, captured via the runner's
     `_agent_steps.log` (the FileLoggingVisualizer logs every tool call and
     its observation to this file, in the workspace directory).
  6. Shuts down the tmux session gracefully.
  7. Removes the CFD team overlay via another unpack_sciencehands.py --restore.

Run:
    export GH_TOKEN=ghp_...
    export LLM_API_KEY=sk-...
    export REPO=NLR-Theseus/discoverybench_assistant_polling_testing  # optional
    export SCIENCEHANDS_E2E_TIMEOUT=180  # optional

    pytest tests/app/test_coadvisor_lists_cfd_roles_e2e.py --run-integration -s
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]

from sciencehands.app import app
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
# Constants
# ---------------------------------------------------------------------------

TEST_SESSION_PREFIX = "sh_test_cfd_roles_"
CFD_VARIATION_ID = "SH_CFD_TEAM_0"
# Identity class only present once the CFD overlay (not the default team) is installed.
CFD_MARKER_IDENTITY = "cfd_scientist_agent"

SCIENCEHANDS_ROOT = PROJECT_ROOT / "sciencehands"
INSTALLER_SCRIPT = (
    PROJECT_ROOT
    / "third_party"
    / "sciencehands-awesome-contrib"
    / "scripts"
    / "unpack_sciencehands.py"
)

TASK_PROMPT_BODY = (
    "What are the available team members to recruit?"
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _restore_overlay(*, allow_missing: bool) -> None:
    """Run unpack_sciencehands.py --restore against the local sciencehands tree."""
    result = subprocess.run(
        [
            sys.executable,
            str(INSTALLER_SCRIPT),
            "--restore",
            "--sciencehands-root",
            str(SCIENCEHANDS_ROOT),
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        no_overlay = "no managed ScienceHands overlay found" in result.stderr
        if not (allow_missing and no_overlay):
            raise AssertionError(
                f"unpack_sciencehands.py --restore failed (rc={result.returncode}): "
                f"{result.stderr.strip()}"
            )


def _build_runner_command(
    runner_script: str,
    session: AgentSession,
    trigger: Trigger,
) -> str:
    """Same logic as app.py's _build_runner_command (see test_base_runner_startup.py)."""
    ws_dir = os.path.expanduser(f"~/.sciencehands_runs/{session.session_id}")
    os.makedirs(ws_dir, exist_ok=True)

    trigger_file = os.path.join(ws_dir, "initial_trigger.json")
    with open(trigger_file, "w") as f:
        json.dump(trigger_to_dict(trigger), f, indent=2)

    inbox_dir = os.path.join(ws_dir, "inbox")

    cmd_parts = [
        f"python {runner_script}",
        f"--role {session.role.value}",
        f"--repo {session.repo}",
        "--agent-role-config default.yaml",
        "--execution-environment default",
        f"--trigger-file {trigger_file}",
        f"--workspace-dir {ws_dir}",
        f"--inbox-dir {inbox_dir}",
        "--is-main-role",
    ]
    return " ".join(cmd_parts)


def _wait_for_status(
    ws_dir: str, target_statuses: list[str], timeout_s: int, poll_interval: float = 5.0
) -> Optional[dict]:
    """Poll status.json until status is one of target_statuses, or timeout."""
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
                    print(f"  [{elapsed}s] status: {current} — {data.get('detail', '')}")
                    last_status = current
                if current == "crashed":
                    return data
                if current in target_statuses:
                    return data
            except (json.JSONDecodeError, OSError):
                pass
        time.sleep(poll_interval)

    return None


def _wait_for_log_marker(
    ws_dir: str, marker: str, timeout_s: int, poll_interval: float = 5.0
) -> Optional[str]:
    """Poll _agent_steps.log for a marker string, returning the log text once found."""
    log_file = Path(ws_dir) / "_agent_steps.log"
    start = time.time()

    while time.time() - start < timeout_s:
        if log_file.exists():
            text = log_file.read_text(errors="replace")
            if marker in text:
                return text
        time.sleep(poll_interval)

    return log_file.read_text(errors="replace") if log_file.exists() else None


# ---------------------------------------------------------------------------
# Test
# ---------------------------------------------------------------------------


def run_test(repo: str, timeout_s: int, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the E2E test."""
    for var in ("GH_TOKEN", "LLM_API_KEY"):
        assert os.environ.get(var), f"{var} not set"

    runner_script = str(PROJECT_ROOT / "sciencehands" / "app" / "base_runner.py")
    assert Path(runner_script).exists(), f"runner script not found at {runner_script}"
    assert INSTALLER_SCRIPT.exists(), f"unpack_sciencehands.py not found at {INSTALLER_SCRIPT}"

    # --- 1. Clean up any existing team overlay ---
    print("[test] restoring sciencehands tree to its pre-overlay state...")
    _restore_overlay(allow_missing=True)
    print("  restore ✅")

    session_id = f"{TEST_SESSION_PREFIX}{int(time.time())}"
    ws_dir = os.path.expanduser(f"~/.sciencehands_runs/{session_id}")

    session = AgentSession(
        session_id=session_id,
        repo=repo,
        role=AgentRole.COADVISOR,
        status=SessionStatus.STARTING,
        tmux_session_name=session_id.replace("/", "_").replace("-", "_"),
        workspace_dir=ws_dir,
    )

    # Shaped like poll_team_discussion_comments' real discussion_comment triggers
    # (app.py) — kind/number/discussion_comment_id follow the team-discussion
    # schema, not the per-issue one, since this is a team trigger.
    trigger = Trigger(
        kind="discussion_comment",
        url=f"https://github.com/{repo}/discussions/1",
        title="Team Discussion comment from test-harness",
        body=TASK_PROMPT_BODY,
        actor="test-harness",
        key=f"disc_comment_test_list_roles_{session_id}",
        repo=repo,
        number=1,
        discussion_comment_id=f"test_node_{session_id}",
    )

    # --- 2. Build the runner command (CFD variation auto-installs on runner startup) ---
    print("[test] building coadvisor runner command...")
    runner_cmd = _build_runner_command(runner_script, session, trigger)
    print(f"  cmd: {runner_cmd[:120]}...")

    registry_path = Path(ws_dir) / "test_sessions.json"
    registry = SessionRegistry(path=registry_path)
    session_mgr = SessionManager(
        agent_role="coadvisor",
        agent_role_config="default.yaml",
        execution_environment="default",
        registry=registry,
        max_cosolvers=2,
    )

    tmux_name = session.tmux_session_name
    passed = False
    monkeypatch.setenv("SCIENCEHANDS_TEAM", CFD_VARIATION_ID)

    try:
        app._maybe_auto_install_team(repo_root=PROJECT_ROOT)
        # --- 3. Launch the runner via tmux (same as production) ---
        print("[test] starting tmux session via SessionManager...")
        registry.register(session)
        session_mgr.start_session(session, runner_cmd)

        print(f"  tmux session: {tmux_name}")
        print(f"  debug: tmux attach -t {tmux_name}")

        time.sleep(2)
        if not tmux_session_exists(tmux_name):
            launcher = Path(ws_dir) / "launch.sh"
            detail = f"\nlaunch.sh:\n{launcher.read_text()}" if launcher.exists() else ""
            pytest.fail(f"tmux session did not start{detail}")
        print("  tmux session alive ✅")

        # --- 4/5. Wait for the coadvisor to call list_available_roles and finish its turn ---
        print(f"\n[test] waiting for the coadvisor's turn to complete (timeout={timeout_s}s)...")
        status = _wait_for_status(
            ws_dir, target_statuses=["idle", "waiting"], timeout_s=timeout_s
        )
        if status is None:
            status_file = Path(ws_dir) / "status.json"
            detail = f" (last status.json: {status_file.read_text()})" if status_file.exists() else ""
            pytest.fail(f"runner did not complete turn within {timeout_s}s{detail}")
        assert status.get("status") != "crashed", (
            f"runner crashed before completing turn: {status.get('detail', '')}"
        )
        print(f"  runner reached status: {status['status']} ✅")

        print(f"\n[test] waiting for '{CFD_MARKER_IDENTITY}' in _agent_steps.log (timeout={timeout_s}s)...")
        log_text = _wait_for_log_marker(ws_dir, CFD_MARKER_IDENTITY, timeout_s=timeout_s)
        assert log_text is not None, "_agent_steps.log was never created"
        assert "list_available_roles" in log_text, (
            f"list_available_roles tool call not found in _agent_steps.log\nlog tail:\n{log_text[-2000:]}"
        )
        assert CFD_MARKER_IDENTITY in log_text, (
            f"CFD identity class '{CFD_MARKER_IDENTITY}' not found in tool result\nlog tail:\n{log_text[-2000:]}"
        )
        print(f"  '{CFD_MARKER_IDENTITY}' found in list_available_roles tool result ✅")

        passed = True
    finally:
        # --- 6. Shut down gracefully (stops the agent-server container, then tmux) ---
        print("\n[test] shutting down...")
        session_mgr.stop_session(session.session_id)
        if tmux_session_exists(tmux_name):
            tmux_kill_session(tmux_name)
            print(f"  killed tmux session {tmux_name}")
        else:
            print(f"  session stopped (container + tmux): {tmux_name}")

        if passed:
            try:
                shutil.rmtree(ws_dir)
                print(f"  removed {ws_dir}")
            except Exception as e:
                print(f"  cleanup warning: {e}")
            try:
                registry_path.unlink(missing_ok=True)
            except Exception:
                pass
        else:
            print(f"  preserving workspace for diagnostics: {ws_dir}")

        # --- 7. Remove the CFD team overlay ---
        print("[test] restoring sciencehands tree (removing CFD overlay)...")
        try:
            _restore_overlay(allow_missing=False)
            print("  restore ✅")
        except AssertionError as e:
            print(f"  cleanup warning: {e}")


# ---------------------------------------------------------------------------
# pytest entry point
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.docker
@pytest.mark.llm
@pytest.mark.network
@pytest.mark.slow
def test_coadvisor_lists_cfd_roles_e2e(monkeypatch: pytest.MonkeyPatch) -> None:
    if not os.environ.get("GH_TOKEN"):
        pytest.skip("GH_TOKEN is required for the CFD roles integration test")
    if not os.environ.get("LLM_API_KEY"):
        pytest.skip("LLM_API_KEY is required for the CFD roles integration test")

    repo = os.getenv("REPO", "NLR-Theseus/discoverybench_assistant_polling_testing")
    timeout = int(os.getenv("SCIENCEHANDS_E2E_TIMEOUT", "180"))
    run_test(repo=repo, timeout_s=timeout, monkeypatch=monkeypatch)
