#!/usr/bin/env python3
"""
E2E Integration Test: mid-run usage.json snapshot + daemon aggregation.

Verifies the token-accounting path that lets the host daemon observe an
agent's cumulative spend *while its turn is still running*:

  1. Launches a real cosolver session in tmux/Docker with an initial
     ``cosolver_task`` trigger whose task requires several sequential agent
     actions (each one an LLM completion), and which is deliberately padded
     with in-container sleeps so the single ``conversation.run()`` spans
     several ``TOKEN_USAGE_LOG_INTERVAL_S`` boundaries.
  2. Polls the host workspace for a ``usage.json`` snapshot labelled
     ``in-progress`` — the label the runner writes only while the conversation
     thread is alive — proving the periodic branch of the inbox loop wrote it
     mid-turn rather than after the turn ended.
  3. Asserts the snapshot carries real cumulative token/cost statistics
     (prompt+completion > 0, cost >= 0, per-LLM breakdown keyed by usage_id).
  4. Runs the daemon-side ``_log_aggregated_token_usage`` against a registry
     containing this session and asserts it reports the same numbers (not
     "no snapshot yet" / "snapshot present but empty" / "STALE").
  5. Waits for a second snapshot and asserts the counters are cumulative
     (monotonically non-decreasing) and the daemon view tracks the update.

This is a host-level E2E test: it spawns a real tmux session, a real Docker
container, and makes real LLM calls. It is slow (several minutes) and costs
money.

Usage:
    export GH_TOKEN=ghp_...
    export LLM_API_KEY=sk-...

    python tests/app/test_mid_run_usage_snapshot.py \\
        --repo NLR-Theseus/discoverybench_assistant_testing \\
        [--timeout 600]
"""

from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import sys
import time
from contextlib import redirect_stdout
from pathlib import Path
from typing import Optional

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]

from sciencehands.app.app import _log_aggregated_token_usage
from sciencehands.app.base_runner import TOKEN_USAGE_LOG_INTERVAL_S
from sciencehands.app.data_models import AgentRole, AgentSession, SessionStatus, Trigger
from sciencehands.app.session_manager import (
    SessionManager,
    SessionRegistry,
    tmux_kill_session,
    tmux_session_exists,
    trigger_to_dict,
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

TEST_SESSION_PREFIX = "sh_test_usage_"

# A multi-action task: each numbered step must be a separate agent action, so
# the turn spans several LLM completions. The padding totals ~8 minutes — many
# multiples of TOKEN_USAGE_LOG_INTERVAL_S — so several snapshots land while
# conversation.run() is still alive, regardless of container-startup jitter.
MULTI_STEP_TASK = (
    "Skip task_intake. Do NOT batch these steps: perform each numbered step as a "
    "SEPARATE action, one per turn, waiting for the result of each before starting "
    "the next.\n"
    + "".join(
        f"{i}. Run the bash command: sleep 30 && echo step-{i}-done\n"
        for i in range(1, 17)
    )
    + "17. Call the message_coadvisor tool with message='all steps complete'.\n"
    "Do not skip, reorder, or combine steps. Do not post anything to GitHub."
)

# How long to wait for the first mid-run snapshot. Generous: it covers Docker
# container startup, repo clone, MCP dependency install, and the first LLM
# completion, on top of several snapshot intervals.
FIRST_SNAPSHOT_TIMEOUT_S = 600

# How long to wait for a second, later snapshot once the first has landed.
SECOND_SNAPSHOT_TIMEOUT_S = int(TOKEN_USAGE_LOG_INTERVAL_S * 6)

COMBINED_COUNTER_KEYS = (
    "prompt_tokens",
    "completion_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _read_status(ws_dir: str) -> Optional[dict]:
    status_file = Path(ws_dir) / "status.json"
    if not status_file.exists():
        return None
    try:
        return json.loads(status_file.read_text())
    except (json.JSONDecodeError, OSError):
        return None


def _read_snapshot(ws_dir: str) -> Optional[dict]:
    usage_file = Path(ws_dir) / "usage.json"
    if not usage_file.exists():
        return None
    try:
        return json.loads(usage_file.read_text())
    except (json.JSONDecodeError, OSError):
        # Torn read against the runner's atomic replace — retry next poll.
        return None


def _wait_for_snapshot(
    ws_dir: str,
    timeout_s: int,
    *,
    newer_than_ts: float = 0.0,
    require_label: Optional[str] = None,
    poll_interval: float = 2.0,
) -> tuple[Optional[dict], Optional[str]]:
    """Poll usage.json for a snapshot with ts > newer_than_ts.

    ``label`` is written atomically inside the snapshot, so it — not a separate
    read of status.json — records whether the conversation thread was alive at
    write time. With ``require_label`` set, non-matching snapshots are skipped
    and the wait continues; it aborts early once the runner reports idle, since
    no later snapshot can carry that label.
    """
    start = time.time()
    while time.time() - start < timeout_s:
        snap = _read_snapshot(ws_dir)
        status = (_read_status(ws_dir) or {}).get("status")
        if snap is not None and snap.get("ts", 0.0) > newer_than_ts:
            elapsed = int(time.time() - start)
            print(
                f"  [{elapsed}s] usage.json snapshot: "
                f"label={snap.get('label')!r} runner_status={status!r} "
                f"combined={snap.get('combined')}"
            )
            if require_label is None or snap.get("label") == require_label:
                return snap, status
            newer_than_ts = snap["ts"]
        if require_label == "in-progress" and status in ("idle", "stopped", "crashed"):
            print(f"  runner reached status={status!r} without an in-progress snapshot")
            return None, status
        time.sleep(poll_interval)
    return None, (_read_status(ws_dir) or {}).get("status")


def _aggregated_view(session_mgr) -> str:
    """Capture the daemon's aggregated usage table as a string."""
    buf = io.StringIO()
    with redirect_stdout(buf):
        _log_aggregated_token_usage(session_mgr)
    return buf.getvalue()


def _build_cosolver_runner_command(
    runner_script: str,
    session: AgentSession,
    trigger: Trigger,
) -> str:
    ws_dir = session.workspace_dir or os.path.expanduser(
        f"~/.sciencehands_runs/{session.session_id}"
    )
    os.makedirs(ws_dir, exist_ok=True)

    trigger_file = os.path.join(ws_dir, "initial_trigger.json")
    with open(trigger_file, "w") as f:
        json.dump(trigger_to_dict(trigger), f, indent=2)

    return " ".join(
        [
            f"python {runner_script}",
            "--role cosolver",
            f"--repo {session.repo}",
            "--execution-environment default",
            f"--trigger-file {trigger_file}",
            f"--workspace-dir {ws_dir}",
            f"--inbox-dir {os.path.join(ws_dir, 'inbox')}",
        ]
    )


def _check_snapshot_shape(snap: dict) -> Optional[str]:
    """Return an error string if the snapshot isn't a valid cumulative one."""
    combined = snap.get("combined")
    if not isinstance(combined, dict):
        return f"snapshot has no 'combined' block: {snap}"
    for key in COMBINED_COUNTER_KEYS:
        if key not in combined:
            return f"snapshot 'combined' missing {key}: {combined}"
        if not isinstance(combined[key], int) or combined[key] < 0:
            return f"snapshot 'combined'.{key} is not a non-negative int: {combined}"
    if "cost" not in combined or combined["cost"] < 0:
        return f"snapshot 'combined'.cost invalid: {combined}"
    if combined["prompt_tokens"] + combined["completion_tokens"] <= 0:
        return (
            "snapshot was written with zero cumulative tokens — the runner should "
            f"skip writing until the first LLM completion lands: {combined}"
        )
    per_llm = snap.get("per_llm")
    if not isinstance(per_llm, dict) or not per_llm:
        return f"snapshot has no per-LLM breakdown: {per_llm}"
    return None


# ---------------------------------------------------------------------------
# Test body
# ---------------------------------------------------------------------------


def run_test(repo: str, timeout_s: int) -> bool:
    """Run the mid-run usage snapshot E2E test. Returns True on pass."""

    for var in ("GH_TOKEN", "LLM_API_KEY"):
        if not os.environ.get(var):
            print(f"FAIL: {var} not set")
            return False

    runner_script = str(PROJECT_ROOT / "sciencehands" / "app" / "base_runner.py")
    if not Path(runner_script).exists():
        print(f"FAIL: runner script not found at {runner_script}")
        return False

    ts = int(time.time())
    cosolver_id = f"{TEST_SESSION_PREFIX}cosolver_{ts}"
    cosolver_ws = os.path.expanduser(f"~/.sciencehands_runs/{cosolver_id}")
    os.makedirs(cosolver_ws, exist_ok=True)

    registry = SessionRegistry(path=Path(cosolver_ws) / "test_registry.json")
    session_mgr = SessionManager(registry=registry, max_cosolvers=2)

    issue_number = 1  # synthetic — no real GitHub issue needed
    issue_url = f"https://github.com/{repo}/issues/{issue_number}"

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
        title="Usage snapshot test: multi-step task",
        body=MULTI_STEP_TASK,
        actor="coadvisor:test",
        key=f"cosolver_task_usage_{ts}",
        repo=repo,
        number=issue_number,
    )

    tmux_name = cosolver.tmux_session_name
    passed = False
    try:
        # ------------------------------------------------------------------ #
        # 1. Start the cosolver                                                #
        # ------------------------------------------------------------------ #
        runner_cmd = _build_cosolver_runner_command(
            runner_script, cosolver, initial_trigger
        )
        print("[test] starting cosolver tmux session...")
        session_mgr.start_session(cosolver, runner_cmd)
        time.sleep(2)
        if not tmux_session_exists(tmux_name):
            print(f"FAIL: cosolver tmux session '{tmux_name}' did not start")
            return False
        print(f"  tmux session alive: {tmux_name} ✅")
        print(f"  debug: tmux attach -t {tmux_name}")

        # No snapshot may exist before the first interval elapses.
        if _read_snapshot(cosolver_ws) is not None:
            print("FAIL: usage.json existed before the runner even started")
            return False

        # ------------------------------------------------------------------ #
        # 2. Wait for the first mid-run snapshot                               #
        # ------------------------------------------------------------------ #
        first_timeout = min(FIRST_SNAPSHOT_TIMEOUT_S, timeout_s)
        print(
            f"\n[test] waiting up to {first_timeout}s for a mid-turn snapshot "
            f"(interval={TOKEN_USAGE_LOG_INTERVAL_S}s)..."
        )
        snap1, status1 = _wait_for_snapshot(
            cosolver_ws, timeout_s=first_timeout, require_label="in-progress"
        )
        if snap1 is None:
            print(
                f"FAIL: no in-progress usage.json snapshot within {first_timeout}s "
                f"(runner status={status1!r}); the turn never spanned a "
                f"TOKEN_USAGE_LOG_INTERVAL_S boundary while alive"
            )
            return False
        print("  snapshot written mid-turn (label='in-progress') ✅")

        # ------------------------------------------------------------------ #
        # 3. Assert it carries real cumulative stats                           #
        # ------------------------------------------------------------------ #
        shape_err = _check_snapshot_shape(snap1)
        if shape_err:
            print(f"FAIL: {shape_err}")
            return False
        c1 = snap1["combined"]
        print(
            f"  cumulative stats ✅  p={c1['prompt_tokens']} "
            f"c={c1['completion_tokens']} cr={c1['cache_read_tokens']} "
            f"cw={c1['cache_write_tokens']} $={c1['cost']:.4f}"
        )

        # ------------------------------------------------------------------ #
        # 4. Assert the daemon's aggregated view sees the same numbers         #
        # ------------------------------------------------------------------ #
        print("\n[test] rendering daemon aggregated usage view...")
        view = _aggregated_view(session_mgr)
        print(view)

        for bad in (
            "no snapshot yet",
            "no LLM completion yet",
            "snapshot present but empty",
            "snapshot read error",
            "STALE",
        ):
            if bad in view:
                print(f"FAIL: aggregated view reported '{bad}' for a live snapshot")
                return False
        if cosolver_id not in view:
            print(f"FAIL: aggregated view did not list session {cosolver_id}")
            return False
        for token in (
            f"p={c1['prompt_tokens']}",
            f"c={c1['completion_tokens']}",
            f"$={c1['cost']:.4f}",
        ):
            if token not in view:
                print(
                    f"FAIL: aggregated view missing '{token}'; the daemon is not "
                    f"reading the snapshot the runner wrote.\n{view}"
                )
                return False
        print("  daemon aggregated view matches the snapshot ✅")

        # ------------------------------------------------------------------ #
        # 5. Assert the next interval updates the snapshot cumulatively        #
        # ------------------------------------------------------------------ #
        print(
            f"\n[test] waiting up to {SECOND_SNAPSHOT_TIMEOUT_S}s for a second "
            f"snapshot..."
        )
        snap2, status2 = _wait_for_snapshot(
            cosolver_ws,
            timeout_s=SECOND_SNAPSHOT_TIMEOUT_S,
            newer_than_ts=snap1["ts"],
        )
        if snap2 is None:
            print(
                f"FAIL: usage.json was not refreshed within "
                f"{SECOND_SNAPSHOT_TIMEOUT_S}s (runner status={status2!r})"
            )
            return False

        shape_err = _check_snapshot_shape(snap2)
        if shape_err:
            print(f"FAIL: second snapshot invalid: {shape_err}")
            return False

        c2 = snap2["combined"]
        for key in COMBINED_COUNTER_KEYS + ("cost",):
            if c2[key] < c1[key]:
                print(
                    f"FAIL: '{key}' went backwards between snapshots "
                    f"({c1[key]} → {c2[key]}); usage must be cumulative"
                )
                return False
        if c2["prompt_tokens"] + c2["completion_tokens"] == (
            c1["prompt_tokens"] + c1["completion_tokens"]
        ):
            print(
                "  WARNING: token counts unchanged between snapshots; the agent "
                "may have been between LLM calls for the whole interval"
            )
        print(
            f"  cumulative growth ✅  p={c1['prompt_tokens']}→{c2['prompt_tokens']} "
            f"c={c1['completion_tokens']}→{c2['completion_tokens']} "
            f"$={c1['cost']:.4f}→{c2['cost']:.4f}"
        )

        view2 = _aggregated_view(session_mgr)
        print(view2)
        if f"p={c2['prompt_tokens']}" not in view2:
            print(
                f"FAIL: aggregated view still shows stale numbers after the "
                f"snapshot was refreshed.\n{view2}"
            )
            return False
        print("  daemon aggregated view tracks the refreshed snapshot ✅")

        print("\n" + "=" * 60)
        print("PASS: mid-run usage snapshot + daemon aggregation")
        print("=" * 60)
        passed = True
        return True

    finally:
        print("\n[test] cleaning up...")
        if tmux_session_exists(tmux_name):
            tmux_kill_session(tmux_name)
            print(f"  killed tmux session {tmux_name}")
        try:
            container_id_file = Path(cosolver_ws) / "container.id"
            if container_id_file.exists():
                cid = container_id_file.read_text().strip()
                os.system(f"docker rm -f {cid} >/dev/null 2>&1")
                print(f"  removed container {cid[:12]}")
        except OSError as e:
            print(f"  cleanup warning (container): {e}")
        if passed:
            try:
                shutil.rmtree(cosolver_ws)
                print("  removed cosolver workspace")
            except OSError as e:
                print(f"  cleanup warning (workspace): {e}")
        else:
            print(f"  workspace kept for debugging: {cosolver_ws}")


# ---------------------------------------------------------------------------
# pytest entry point
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.docker
@pytest.mark.llm
@pytest.mark.network
@pytest.mark.slow
def test_mid_run_usage_snapshot_e2e() -> None:
    if not os.environ.get("GH_TOKEN"):
        pytest.skip("GH_TOKEN is required for the mid-run usage snapshot test")
    if not os.environ.get("LLM_API_KEY"):
        pytest.skip("LLM_API_KEY is required for the mid-run usage snapshot test")

    repo = os.getenv("REPO", "NLR-Theseus/discoverybench_assistant_testing")
    timeout = int(os.getenv("SCIENCEHANDS_E2E_TIMEOUT", "600"))
    assert run_test(repo=repo, timeout_s=timeout)


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------


def main() -> None:
    ap = argparse.ArgumentParser(
        description="E2E Test: mid-run usage.json snapshot + daemon aggregation"
    )
    ap.add_argument(
        "--repo",
        default="NLR-Theseus/discoverybench_assistant_testing",
        help="GitHub repo in owner/repo format",
    )
    ap.add_argument(
        "--timeout",
        type=int,
        default=600,
        help="Max seconds to wait for the first snapshot (default: 600)",
    )
    args = ap.parse_args()

    print("=" * 60)
    print("E2E Test: mid-run usage snapshot + daemon aggregation")
    print(f"  repo:     {args.repo}")
    print(f"  interval: {TOKEN_USAGE_LOG_INTERVAL_S}s")
    print("=" * 60)

    sys.exit(0 if run_test(repo=args.repo, timeout_s=args.timeout) else 1)


if __name__ == "__main__":
    main()
