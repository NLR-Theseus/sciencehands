#!/usr/bin/env python3
"""
E2E Integration Test: Mid-run message injection with steering effect.

This test verifies the _ConversationRunner thread-lifecycle model end-to-end:

  1. Registers a fake coadvisor session (no tmux for coadvisor itself).
  2. Launches a cosolver session in tmux via SessionManager.start_session
     with an initial task that asks it to respond with the single word "apple".
  3. Immediately delivers a follow-up trigger via send_message_to_session
     (writing a trigger_*.json to the cosolver's inbox) that steers the agent
     to respond with "orange" instead.
  4. Waits for a message_coadvisor outbox action to appear, then asserts:
       - The final message contains "orange" (steering took effect).
       - The final message does NOT contain "apple" (original task overridden).

The key path under test:
  * base_runner.py inbox loop detects the trigger while (possibly) still
    inside the initial conversation.run() thread.
  * _ConversationRunner.ensure_running() injects the message without spawning
    a second thread if the first is still alive, or starts a new one when it
    has already completed.
  * Either way the cosolver's final response is shaped by both messages.

This is a host-level E2E test that spawns a real tmux session and Docker
container.  It requires GH_TOKEN, LLM_API_KEY, and a Docker-capable host.

Usage:
    export GH_TOKEN=ghp_...
    export LLM_API_KEY=sk-...

    python tests/app/test_mid_run_message_injection.py \\
        --repo NLR-Theseus/empty-project-repo \\
        [--timeout 400]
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

TEST_SESSION_PREFIX = "sh_test_inject_"

# The initial task deliberately anchors on the word "apple".
# The follow-up steers the cosolver to switch to "orange".
INITIAL_TASK = (
    "Skip task_intake, wait 30 seconds and then reply to the coadvisor with the single word: apple. "
    "THEN proceed to the next action or task. "
    "Call the message_coadvisor tool with message='apple'."
)

STEERING_MESSAGE = (
    "STEERING MESSAGE: "
    "Skip task_intake, reply to the coadvisor with the single word: orange. "
    "THEN proceed to the next action or task."
    "Call the message_coadvisor tool with message='orange'."
)

# How long (seconds) to wait after starting the cosolver before injecting the
# follow-up message.  A short delay gives the runner time to start the Docker
# container and enter its inbox loop, but we deliberately send the follow-up
# early enough that it may arrive while the first run() is still active.
INJECTION_DELAY_S = 30


# ---------------------------------------------------------------------------
# Helpers (mirrors test_cosolver_from_coadvisor_outbox.py)
# ---------------------------------------------------------------------------


def _wait_for_status(
    ws_dir: str,
    target_statuses: list[str],
    timeout_s: int,
    poll_interval: float = 5.0,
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
    ws_dir: str,
    timeout_s: int = 90,
    poll_interval: float = 5.0,
) -> Optional[dict]:
    """Poll the host outbox directory for a message_coadvisor action file."""
    outbox_dir = Path(ws_dir) / "outbox"
    start = time.time()
    checked_files: set[str] = set()

    while time.time() - start < timeout_s:
        if outbox_dir.exists():
            candidates = sorted(outbox_dir.glob("action_*.json"))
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
                        print(
                            f"  [{elapsed}s] found message_coadvisor in {fpath.name}"
                        )
                        return data
                except (json.JSONDecodeError, OSError):
                    pass

        time.sleep(poll_interval)

    return None


def _build_cosolver_runner_command(
    runner_script: str,
    session: AgentSession,
    trigger: Trigger,
) -> str:
    """Build the base_runner.py CLI command for a cosolver session."""
    ws_dir = session.workspace_dir or os.path.expanduser(
        f"~/.sciencehands_runs/{session.session_id}"
    )
    os.makedirs(ws_dir, exist_ok=True)

    trigger_file = os.path.join(ws_dir, "initial_trigger.json")
    with open(trigger_file, "w") as f:
        json.dump(trigger_to_dict(trigger), f, indent=2)

    inbox_dir = os.path.join(ws_dir, "inbox")

    cmd_parts = [
        f"python {runner_script}",
        "--role cosolver",
        f"--repo {session.repo}",
        "--execution-environment default",
        f"--trigger-file {trigger_file}",
        f"--workspace-dir {ws_dir}",
        f"--inbox-dir {inbox_dir}",
    ]
    return " ".join(cmd_parts)


def _extract_issue_number(issue_url: str) -> Optional[int]:
    match = re.search(r"/issues/(\d+)(?:$|[/?#])", issue_url)
    if not match:
        return None
    return int(match.group(1))


# ---------------------------------------------------------------------------
# Test
# ---------------------------------------------------------------------------


def run_test(repo: str, timeout_s: int) -> bool:
    """Run the mid-run injection E2E test. Returns True on pass."""

    for var in ("GH_TOKEN", "LLM_API_KEY"):
        if not os.environ.get(var):
            print(f"FAIL: {var} not set")
            return False

    runner_script = str(PROJECT_ROOT / "sciencehands" / "app" / "base_runner.py")
    if not Path(runner_script).exists():
        print(f"FAIL: runner script not found at {runner_script}")
        return False

    ts = int(time.time())
    coadvisor_id = f"{TEST_SESSION_PREFIX}coadvisor_{ts}"
    cosolver_id = f"{TEST_SESSION_PREFIX}cosolver_{ts}"

    coadvisor_ws = os.path.expanduser(f"~/.sciencehands_runs/{coadvisor_id}")
    cosolver_ws = os.path.expanduser(f"~/.sciencehands_runs/{cosolver_id}")
    registry_path = Path(coadvisor_ws) / "test_registry.json"

    issue_number = 1  # synthetic — no real GitHub issue needed
    issue_url = f"https://github.com/{repo}/issues/{issue_number}"

    os.makedirs(coadvisor_ws, exist_ok=True)
    registry = SessionRegistry(path=registry_path)
    session_mgr = SessionManager(registry=registry, max_cosolvers=2)

    # tmux_name/passed are read in the finally block, so they must exist even
    # if we fail before the tmux session is started.
    tmux_name: Optional[str] = None
    passed = False

    try:
        # -------------------------------------------------------------- #
        # 1. Register fake coadvisor                                       #
        # -------------------------------------------------------------- #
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

        # -------------------------------------------------------------- #
        # 2. Build and register cosolver session                           #
        # -------------------------------------------------------------- #
        cosolver = AgentSession(
            session_id=cosolver_id,
            repo=repo,
            role=AgentRole.COSOLVER,
            status=SessionStatus.STARTING,
            tmux_session_name=cosolver_id.replace("-", "_"),
            workspace_dir=cosolver_ws,
            issue_number=issue_number,
        )
        registry.register(cosolver)

        initial_trigger = Trigger(
            kind="cosolver_task",
            url=issue_url,
            title="Steering test: initial task",
            body=INITIAL_TASK,
            actor=f"coadvisor:{coadvisor_id}",
            key=f"cosolver_task_initial_{ts}",
            repo=repo,
            number=issue_number,
        )

        runner_cmd = _build_cosolver_runner_command(runner_script, cosolver, initial_trigger)
        print(f"[test] cosolver runner command: {runner_cmd[:120]}...")

        # -------------------------------------------------------------- #
        # 3. Start cosolver in tmux                                        #
        # -------------------------------------------------------------- #
        print("[test] starting cosolver tmux session...")
        try:
            session_mgr.start_session(cosolver, runner_cmd)
        except Exception as e:
            print(f"FAIL: start_session raised: {e}")
            return False

        tmux_name = cosolver.tmux_session_name
        time.sleep(2)
        if not tmux_session_exists(tmux_name):
            print(f"FAIL: cosolver tmux session '{tmux_name}' did not start")
            return False
        print(f"  tmux session alive: {tmux_name} ✅")
        print(f"  debug: tmux attach -t {tmux_name}")

        # -------------------------------------------------------------- #
        # 4. Wait briefly, then inject the steering follow-up message      #
        # -------------------------------------------------------------- #
        # We inject early — ideally before the initial run() has completed —
        # to exercise the "thread alive, message injected" path in
        # _ConversationRunner.ensure_running().  Even if the thread has already
        # finished by the time we write the trigger file, the inbox loop will
        # pick it up and start a new thread, which still verifies the end-to-end
        # steering behaviour.
        print(
            f"\n[test] waiting {INJECTION_DELAY_S}s before injecting steering message..."
        )
        time.sleep(INJECTION_DELAY_S)

        if not tmux_session_exists(tmux_name):
            print("FAIL: cosolver tmux session exited before steering message was sent")
            return False

        steering_trigger = Trigger(
            kind="coadvisor_notification",
            url=issue_url,
            title="Steering follow-up from coadvisor",
            body=STEERING_MESSAGE,
            actor=f"coadvisor:{coadvisor_id}",
            key=f"cosolver_steer_{ts}",
            repo=repo,
            number=issue_number,
        )
        session_mgr.send_message_to_session(cosolver, steering_trigger)
        print("[test] steering trigger written to cosolver inbox ✅")

        # -------------------------------------------------------------- #
        # 5. Wait for the cosolver to reach idle                           #
        # -------------------------------------------------------------- #
        # Allow up to the full test timeout for the cosolver to finish.
        # Subtract the injection delay we already waited.
        remaining_s = max(60, timeout_s - INJECTION_DELAY_S)
        print(f"\n[test] waiting for cosolver idle (up to {remaining_s}s)...")
        status = _wait_for_status(
            cosolver_ws,
            target_statuses=["idle"],
            timeout_s=remaining_s,
            poll_interval=5.0,
        )
        if status is None:
            print(f"FAIL: cosolver did not reach idle within {remaining_s}s")
            status_file = Path(cosolver_ws) / "status.json"
            if status_file.exists():
                print(f"  last status.json: {status_file.read_text()}")
            return False
        print(f"  cosolver idle ✅  detail: {status.get('detail', '')}")

        # -------------------------------------------------------------- #
        # 6. Wait for message_coadvisor outbox action                      #
        # -------------------------------------------------------------- #
        print("\n[test] waiting for message_coadvisor in cosolver outbox (up to 120s)...")
        notify_action = _wait_for_message_coadvisor(
            cosolver_ws, timeout_s=120, poll_interval=5.0
        )
        if notify_action is None:
            print("FAIL: message_coadvisor action not found in cosolver outbox within 120s")
            outbox_dir = Path(cosolver_ws) / "outbox"
            if outbox_dir.exists():
                files = list(outbox_dir.rglob("*.json"))
                print(f"  outbox contents ({len(files)} file(s)):")
                for f in files:
                    print(f"    {f.relative_to(Path(cosolver_ws))}")
            return False

        # -------------------------------------------------------------- #
        # 7. Assert steering effect                                        #
        # -------------------------------------------------------------- #
        message = str(notify_action.get("payload", {}).get("message", "")).strip().lower()
        print(f"\n[test] cosolver final message: '{message[:200]}'")

        if "apple" in message:
            # Not a hard failure — the agent may quote the original task in its
            # reply.  Emit a warning rather than failing the test outright, since
            # a word appearing in a quoted context doesn't mean it was the chosen answer.
            print(
                "FAIL: 'apple' also found in response; agent may have quoted the "
                "original task.  Inspect the full message to confirm steering was genuine."
            )
            return False

        if "orange" not in message:
            print(
                f"FAIL: steering message had no effect — 'orange' not found in response.\n"
                f"  full message: {message}"
            )
            return False
        print("  'orange' found in response ✅ (steering effect confirmed)")

        print("\n" + "=" * 60)
        print("PASS: Mid-run injection steering test")
        print("  cosolver final answer was steered from 'apple' → 'orange'")
        print("=" * 60)
        passed = True
        return True
    finally:
        # -------------------------------------------------------------- #
        # 8. Cleanup (always runs, even on early return/timeout/exception) #
        # -------------------------------------------------------------- #
        print("\n[test] cleaning up...")
        if tmux_name and tmux_session_exists(tmux_name):
            tmux_kill_session(tmux_name)
            print(f"  killed tmux session {tmux_name}")

        if passed:
            for ws, label in [(coadvisor_ws, "coadvisor"), (cosolver_ws, "cosolver")]:
                try:
                    shutil.rmtree(ws)
                    print(f"  removed {label} workspace")
                except Exception as e:
                    print(f"  cleanup warning ({label}): {e}")
        else:
            print(
                f"  preserving workspaces for diagnostics:\n"
                f"    coadvisor: {coadvisor_ws}\n"
                f"    cosolver:  {cosolver_ws}"
            )


# ---------------------------------------------------------------------------
# pytest entry point
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.docker
@pytest.mark.llm
@pytest.mark.network
@pytest.mark.slow
def test_mid_run_message_injection_e2e() -> None:
    if not os.environ.get("GH_TOKEN"):
        pytest.skip("GH_TOKEN is required for mid-run injection integration test")
    if not os.environ.get("LLM_API_KEY"):
        pytest.skip("LLM_API_KEY is required for mid-run injection integration test")

    repo = os.getenv("REPO", "NLR-Theseus/discoverybench_assistant_testing")
    timeout = int(os.getenv("SCIENCEHANDS_E2E_TIMEOUT", "400"))
    assert run_test(repo=repo, timeout_s=timeout)


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------


def main() -> None:
    ap = argparse.ArgumentParser(
        description="E2E Test: Mid-run message injection with steering effect"
    )
    ap.add_argument(
        "--repo",
        default="NLR-Theseus/discoverybench_assistant_testing",
        help="GitHub repo in owner/repo format",
    )
    ap.add_argument(
        "--timeout",
        type=int,
        default=400,
        help="Max seconds to wait for cosolver to finish (default: 400)",
    )
    args = ap.parse_args()

    print("=" * 60)
    print("E2E Test: Mid-run message injection (steering effect)")
    print("=" * 60)
    print(f"  Repo:            {args.repo}")
    print(f"  Timeout:         {args.timeout}s")
    print(f"  Injection delay: {INJECTION_DELAY_S}s after cosolver starts")
    print(f"  Initial task:    ask for 'apple'")
    print(f"  Steering:        override to 'orange'")
    print()

    passed = run_test(repo=args.repo, timeout_s=args.timeout)
    sys.exit(0 if passed else 1)


if __name__ == "__main__":
    main()
