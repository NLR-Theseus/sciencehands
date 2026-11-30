"""L6: held startup, delegated launches, and pause observability through a live daemon.

Every launch here is attempted by a separately running daemon (spool replay or
outbox delegation), not by calling SessionManager in the test process.
"""

from __future__ import annotations

from contextlib import ExitStack
import json
import os
from pathlib import Path
import time
import uuid

import pytest

from sciencehands.app import control
from sciencehands.app.data_models import AgentRole, Trigger
from sciencehands.app.session_manager import (
    SessionManager,
    SessionRegistry,
    sanitize_tmux_name,
    tmux_session_exists,
    trigger_to_dict,
)
from tests.live_support import (
    LiveDaemon,
    container_runs,
    isolate_live_runtime,
    require_live_environment,
    restore_tmp_path_ownership,
    run_cli,
    stop_registered_sessions,
    wait_for_progress,
    wait_for_prompt,
    wait_for_runner_status,
    wait_until,
)


pytestmark = [
    pytest.mark.integration,
    pytest.mark.docker,
    pytest.mark.network,
    pytest.mark.llm,
    pytest.mark.slow,
]

REQUIRED_ENV = (
    "SCIENCEHANDS_LIVE_GH_REPO",
    "SCIENCEHANDS_LIVE_GH_ISSUE",
    "SCIENCEHANDS_AGENT_SERVER_IMAGE",
    "GH_TOKEN",
    "LLM_MODEL",
    "LLM_API_KEY",
    "LLM_BASE_URL",
)


def _coadvisor_trigger(repo: str, issue: int, body: str) -> tuple[Trigger, str]:
    marker = f"held-launch-{uuid.uuid4().hex}"
    return Trigger(
        kind="issue_created", url=f"https://github.com/{repo}/issues/{issue}",
        title="Live held-launch test", body=f"{marker}. {body}",
        actor="integration-test", key=marker, repo=repo, number=issue,
    ), marker


def _repo_sessions(repo: str) -> dict:
    registry = SessionRegistry()
    return {sid: s for sid, s in registry.sessions.items() if s.repo == repo}


def _spooled(repo: str) -> list[str]:
    return [item["key"] for item in control.read_spool(repo, owner_role="coadvisor")]


def _start_live_coadvisor(tmp_path: Path, repo: str, issue: int, daemon: LiveDaemon, body: str):
    trigger, marker = _coadvisor_trigger(repo, issue, body)
    control.spool_triggers(repo, [trigger_to_dict(trigger)], owner_role="coadvisor")
    sid = SessionManager(registry=SessionRegistry(), max_cosolvers=1)._main_session_id(repo)
    workspace = tmp_path / "runs" / sid
    wait_until(lambda: (workspace / "container.id").is_file(), "daemon-launched coadvisor", timeout=180)
    conversation_id = wait_for_prompt(workspace, 0, marker)
    return sid, workspace, conversation_id


@pytest.mark.parametrize("hold", ["pause", "stop"])
def test_live_keep_hold_daemon_starts_no_agent_until_released(
    hold: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    require_live_environment(REQUIRED_ENV)
    repo = os.environ["SCIENCEHANDS_LIVE_GH_REPO"]
    issue = int(os.environ["SCIENCEHANDS_LIVE_GH_ISSUE"])
    isolate_live_runtime(tmp_path, monkeypatch)
    run_cli(repo, hold)
    held_mode = control.read_control(repo).mode
    assert held_mode is not control.RunMode.RUNNING

    with ExitStack() as cleanup:
        cleanup.callback(restore_tmp_path_ownership, tmp_path)
        cleanup.callback(stop_registered_sessions, tmp_path, repo)
        daemon = LiveDaemon.launch_from_cli(tmp_path, repo, keep_hold=True)
        cleanup.callback(daemon.stop)
        daemon.wait_started()
        assert "keep-hold was passed" in daemon.log()

        trigger, marker = _coadvisor_trigger(
            repo, issue, "Respond with this marker and finish. Do not use tools, "
            "modify files, make GitHub changes, or delegate.",
        )
        control.spool_triggers(repo, [trigger_to_dict(trigger)], owner_role="coadvisor")
        daemon.wait_cycles(3)

        assert control.read_control(repo).mode is held_mode
        assert _spooled(repo) == [marker], "Held daemon dropped or consumed accepted work"
        assert _repo_sessions(repo) == {}, "Held daemon registered a session"
        assert not list((tmp_path / "runs").glob("*/container.id"))
        assert not list((tmp_path / "runs").glob("*/agent_conversations"))

        # Releasing the hold must deliver the same work, proving it was valid
        # work the hold withheld rather than work the daemon ignored.
        run_cli(repo, "resume")
        sid = SessionManager(registry=SessionRegistry(), max_cosolvers=1)._main_session_id(repo)
        workspace = tmp_path / "runs" / sid
        wait_until(lambda: (workspace / "container.id").is_file(), "launch after resume", timeout=180)
        wait_for_prompt(workspace, 0, marker)
        wait_until(lambda: _spooled(repo) == [], "spool acknowledgement after resume", timeout=60)


def test_live_issue_hold_blocks_outbox_delegation_until_issue_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    require_live_environment(REQUIRED_ENV)
    repo = os.environ["SCIENCEHANDS_LIVE_GH_REPO"]
    issue = int(os.environ["SCIENCEHANDS_LIVE_GH_ISSUE"])
    isolate_live_runtime(tmp_path, monkeypatch)

    with ExitStack() as cleanup:
        cleanup.callback(restore_tmp_path_ownership, tmp_path)
        cleanup.callback(stop_registered_sessions, tmp_path, repo)
        daemon = LiveDaemon.launch(tmp_path, repo)
        cleanup.callback(daemon.stop)
        daemon.wait_started()
        coadvisor_sid, coadvisor_ws, coadvisor_conv = _start_live_coadvisor(
            tmp_path, repo, issue, daemon,
            "Respond with this marker and finish. Do not use tools, modify files, "
            "make GitHub changes, or delegate.",
        )
        wait_for_progress(coadvisor_ws, coadvisor_conv)
        wait_for_runner_status(coadvisor_ws, "idle")

        run_cli(repo, "pause", "--issue", str(issue))
        ctl = control.read_control(repo)
        assert ctl.mode is control.RunMode.RUNNING
        assert ctl.effective(issue) is control.RunMode.PAUSED

        outbox = coadvisor_ws / "outbox"
        outbox.mkdir(exist_ok=True)
        markers = {}
        base_ms = int(time.time() * 1000)
        for offset, action in enumerate(("launch_cosolver", "launch_swe_agent")):
            marker = f"held-{action}-{uuid.uuid4().hex}"
            markers[action] = marker
            (outbox / f"action_{base_ms + offset}.json").write_text(json.dumps({
                "action": action,
                "payload": {
                    "task_description": (
                        f"{marker}. Respond with this marker and finish. Do not use "
                        "tools, modify files, make GitHub changes, or delegate."
                    ),
                    "issue_url": f"https://github.com/{repo}/issues/{issue}",
                },
            }))
        daemon.wait_cycles(3)

        delegated = {
            sid: s for sid, s in _repo_sessions(repo).items() if sid != coadvisor_sid
        }
        assert delegated == {}, f"Held issue delegation launched {sorted(delegated)}"
        assert len(list(outbox.glob("action_*.json"))) == 2, (
            "Held delegation was consumed or discarded instead of retained"
        )
        assert not (outbox / "errors").exists() or not any((outbox / "errors").iterdir())
        assert not [
            p for p in (tmp_path / "runs").glob("*/container.id")
            if p.parent.name != coadvisor_sid
        ]

        run_cli(repo, "resume", "--issue", str(issue))

        def delegated_roles() -> set[AgentRole]:
            return {
                s.role for sid, s in _repo_sessions(repo).items() if sid != coadvisor_sid
            }

        wait_until(
            lambda: {AgentRole.COSOLVER, AgentRole.SWE_AGENT} <= delegated_roles(),
            "delegated cosolver and SWE agent after issue resume", timeout=180,
        )
        for sid, session in _repo_sessions(repo).items():
            if session.role is AgentRole.COSOLVER:
                wait_for_prompt(tmp_path / "runs" / sid, 0, markers["launch_cosolver"])
            elif session.role is AgentRole.SWE_AGENT:
                wait_for_prompt(tmp_path / "runs" / sid, 0, markers["launch_swe_agent"])
        wait_until(lambda: not list(outbox.glob("action_*.json")), "outbox drained", timeout=60)


def test_live_pause_is_observable_but_pending_while_a_turn_is_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    require_live_environment(REQUIRED_ENV)
    repo = os.environ["SCIENCEHANDS_LIVE_GH_REPO"]
    issue = int(os.environ["SCIENCEHANDS_LIVE_GH_ISSUE"])
    isolate_live_runtime(tmp_path, monkeypatch)
    sleep_command = "sleep 97"

    with ExitStack() as cleanup:
        cleanup.callback(restore_tmp_path_ownership, tmp_path)
        cleanup.callback(stop_registered_sessions, tmp_path, repo)
        daemon = LiveDaemon.launch(tmp_path, repo)
        cleanup.callback(daemon.stop)
        daemon.wait_started()
        _, workspace, conversation_id = _start_live_coadvisor(
            tmp_path, repo, issue, daemon,
            f"Use a terminal to run exactly `{sleep_command}`, then reply done and "
            "finish. Do not modify files, make GitHub changes, or delegate.",
        )
        container_id = (workspace / "container.id").read_text().strip()
        wait_until(
            lambda: container_runs(container_id, sleep_command),
            "agent's long-running tool step", timeout=240,
        )

        run_cli(repo, "pause")
        log_path = workspace / "runner.log"
        # Observable: the runner sees the request promptly despite the busy turn.
        wait_until(
            lambda: "held (paused)" in log_path.read_text(errors="replace"),
            "runner observed the pause request", timeout=20,
        )
        # Not complete: while the step still runs, no completed pause is reported.
        while container_runs(container_id, sleep_command):
            status = json.loads((workspace / "status.json").read_text()).get("status")
            assert status != "paused", (
                "Runner reported a completed pause while its current step was still executing"
            )
            time.sleep(1)

        assert wait_for_runner_status(workspace, "paused")["status"] == "paused"
        events = workspace / "agent_conversations" / conversation_id / "events"
        settled = len(list(events.glob("event-*.json")))
        daemon.wait_cycles(5)
        assert len(list(events.glob("event-*.json"))) == settled, (
            "Agent kept executing steps after acknowledging pause"
        )
        assert tmux_session_exists(sanitize_tmux_name(workspace.name))
