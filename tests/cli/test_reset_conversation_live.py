"""Live CLI stop/reset/resume against real runners and agent-server containers.

Run with ``pytest --run-integration -s tests/cli/test_reset_conversation_live.py``.
This is a paid test: it requires a disposable GitHub repository and existing
issue, Docker, tmux, a reachable LLM, and the settings listed in REQUIRED_ENV.
The test requests no GitHub writes, but the agent has its normal tools; use only
a repository and credentials dedicated to testing. Run-control reconciliation
is exercised by a separately running daemon.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import uuid

import pytest

from sciencehands.app import control, conversation_state, runner_lock
from sciencehands.app.app import _build_runner_command
from sciencehands.app.data_models import AgentRole, AgentSession, SessionStatus, Trigger
from sciencehands.app.session_manager import (
    SessionManager,
    SessionRegistry,
    sanitize_tmux_name,
    trigger_to_dict,
    tmux_session_exists,
)
from tests.live_support import (
    RUNNER,
    LiveDaemon,
    container_is_running,
    container_name,
    container_runs,
    containers_mounting,
    isolate_live_runtime,
    require_live_environment,
    restore_tmp_path_ownership,
    run_cli,
    run_cli_result,
    temporary_environment,
    wait_for_progress,
    wait_for_prompt,
    wait_for_runner_status,
    wait_until,
    without_active_team_overlay,
)


REQUIRED_ENV = (
    "SCIENCEHANDS_LIVE_GH_REPO",
    "SCIENCEHANDS_LIVE_GH_ISSUE",
    "SCIENCEHANDS_AGENT_SERVER_IMAGE",
    "GH_TOKEN",
    "LLM_MODEL",
    "LLM_API_KEY",
    "LLM_BASE_URL",
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.docker,
    pytest.mark.network,
    pytest.mark.llm,
    pytest.mark.slow,
]


@pytest.mark.parametrize("role", [AgentRole.COADVISOR, AgentRole.COSOLVER, AgentRole.SWE_AGENT])
def test_live_stop_reset_and_resume(
    role: AgentRole, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    require_live_environment(REQUIRED_ENV)
    repo = os.environ["SCIENCEHANDS_LIVE_GH_REPO"]
    issue = int(os.environ["SCIENCEHANDS_LIVE_GH_ISSUE"])
    assert issue > 0
    isolate_live_runtime(tmp_path, monkeypatch)

    registry = SessionRegistry()
    manager = SessionManager(registry=registry, max_cosolvers=1)
    sid = manager._main_session_id(repo) if role is AgentRole.COADVISOR else (
        f"sh_test_reset_{role.value.replace('-', '_')}_{uuid.uuid4().hex}"
    )
    issue_number = None if role is AgentRole.COADVISOR else issue
    session = AgentSession(
        session_id=sid, role=role, repo=repo, tmux_session_name=sid,
        issue_number=issue_number,
    )

    marker = f"reset-test-{uuid.uuid4().hex}"
    trigger = Trigger(
        kind="swe_agent_task" if role is AgentRole.SWE_AGENT else "cosolver_task",
        url=f"https://github.com/{repo}/issues/{issue}",
        title="Live reset conversation test",
        body=(
            f"{marker}. This is a test. Do not modify files, make GitHub changes, "
            "or delegate. Use a terminal to run `sleep 180`, then finish."
        ),
        actor="integration-test", key=marker, repo=repo, number=issue,
    )

    from contextlib import ExitStack

    def cleanup_session() -> None:
        registry.refresh()
        if registry.get_by_id(sid) is not None:
            manager.stop_session(sid)
        (tmp_path / "runs" / sid / "launch.sh").unlink(missing_ok=True)

    with ExitStack() as cleanup:
        cleanup.enter_context(without_active_team_overlay())
        cleanup.callback(restore_tmp_path_ownership, tmp_path)
        cleanup.callback(cleanup_session)
        daemon = LiveDaemon.launch(tmp_path, repo)
        cleanup.callback(daemon.stop)
        daemon.wait_started()

        manager.start_session(
            session,
            _build_runner_command(
                str(RUNNER),
                session,
                trigger,
                agent_role_config="default.yaml",
                is_main_role=role is AgentRole.COADVISOR,
            ),
        )
        workspace = Path(session.workspace_dir)
        old_id = wait_for_prompt(workspace, 0, marker)
        wait_for_progress(workspace, old_id)
        container_id = (workspace / "container.id").read_text().strip()
        assert container_id
        assert runner_lock.runner_alive(workspace) is True
        assert containers_mounting(workspace) == {container_id}

        checkout = f"/workspace/project/{repo.rsplit('/', 1)[1]}"
        local_change = f".sciencehands-live-unpushed-{uuid.uuid4().hex}"
        subprocess.run(
            ["docker", "exec", container_id, "touch", f"{checkout}/{local_change}"],
            check=True, capture_output=True, text=True, timeout=30,
        )

        control_scope = () if issue_number is None else ("--issue", str(issue_number))
        run_cli(repo, "stop", *control_scope)

        def stopped() -> bool:
            registry.refresh()
            current = registry.get_by_id(sid)
            return current is not None and current.status is SessionStatus.STOPPED

        wait_until(stopped, "daemon-confirmed hard stop", timeout=45)
        # Verified stop precedes reset: every resource is gone, not just relabelled.
        stop_state = control.read_control(repo)
        assert sid in stop_state.stopped_sessions
        assert sid in stop_state.completed_stops and sid not in stop_state.pending_stops
        assert not container_is_running(container_id), "The stopped container is still running"
        assert containers_mounting(workspace) == set()
        assert runner_lock.runner_alive(workspace) is False
        assert not tmux_session_exists(sanitize_tmux_name(sid))

        if role is AgentRole.COADVISOR:
            selector = ("--coadvisor",)
        elif role is AgentRole.COSOLVER:
            selector = ("--issue", str(issue))
        else:
            selector = ("--session-id", sid)
        run_cli(repo, "reset-conversation", *selector, "--yes")
        state = conversation_state.read_state(workspace / "agent_conversations")
        assert conversation_state.current_epoch(state) == 1
        assert (workspace / "agent_conversations" / old_id).is_dir()

        run_cli(repo, "resume", *control_scope)
        if role is AgentRole.SWE_AGENT:
            # Issue-scoped resume intentionally leaves stopped ephemeral SWE
            # sessions stopped until explicitly resumed by --session-id.
            run_cli(repo, "resume", "--session-id", sid)
        new_id = wait_for_prompt(workspace, 1, "NEW container with a FRESH clone")
        assert new_id != old_id
        assert (workspace / "agent_conversations" / old_id).is_dir()
        new_container_id = (workspace / "container.id").read_text().strip()
        assert new_container_id and new_container_id != container_id
        assert containers_mounting(workspace) == {new_container_id}
        wait_for_progress(workspace, new_id)
        for event in (workspace / "agent_conversations" / new_id / "events").glob("*.json"):
            assert marker not in event.read_text(errors="replace")
        retired_history = "\n".join(
            event.read_text(errors="replace")
            for event in (workspace / "agent_conversations" / old_id / "events").glob("*.json")
        )
        assert marker in retired_history, "The retired store lost its history"
        state = conversation_state.read_state(workspace / "agent_conversations")
        assert conversation_state.current_epoch(state) == 1
        assert [(e["from_epoch"], e["to_epoch"]) for e in state["resets"]] == [(0, 1)]
        change_check = subprocess.run(
            ["docker", "exec", new_container_id, "test", "!", "-e", f"{checkout}/{local_change}"],
            capture_output=True, text=True, timeout=30,
        )
        assert change_check.returncode == 0, "Hard resume retained the old checkout-local change"
        assert sid not in control.read_control(repo).stopped_sessions


@pytest.mark.parametrize("role", [AgentRole.COADVISOR, AgentRole.COSOLVER])
def test_live_pause_resume_retains_session_and_hard_resume_keeps_history(
    role: AgentRole, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    require_live_environment(REQUIRED_ENV)
    repo = os.environ["SCIENCEHANDS_LIVE_GH_REPO"]
    issue = int(os.environ["SCIENCEHANDS_LIVE_GH_ISSUE"])
    assert issue > 0
    isolate_live_runtime(tmp_path, monkeypatch)

    registry = SessionRegistry()
    manager = SessionManager(registry=registry, max_cosolvers=1)
    sid = manager._main_session_id(repo) if role is AgentRole.COADVISOR else (
        f"sh_test_pause_cosolver_{uuid.uuid4().hex}"
    )
    issue_number = None if role is AgentRole.COADVISOR else issue
    session = AgentSession(
        session_id=sid, role=role, repo=repo, tmux_session_name=sid,
        issue_number=issue_number,
    )

    marker = f"pause-test-{uuid.uuid4().hex}"
    followup_marker = f"pause-followup-{uuid.uuid4().hex}"
    sleep_command = "sleep 43"
    trigger = Trigger(
        kind="issue_created" if role is AgentRole.COADVISOR else "cosolver_task",
        url=f"https://github.com/{repo}/issues/{issue}",
        title="Live pause/resume test",
        body=(
            f"{marker}. Use a terminal to run exactly `{sleep_command}`, then respond "
            f"with {marker} and finish. Do not modify files, make GitHub changes, "
            "or delegate."
        ),
        actor="integration-test", key=marker, repo=repo, number=issue,
    )

    from contextlib import ExitStack

    def cleanup_session() -> None:
        registry.refresh()
        if registry.get_by_id(sid) is not None:
            manager.stop_session(sid)
        (tmp_path / "runs" / sid / "launch.sh").unlink(missing_ok=True)

    with ExitStack() as cleanup:
        cleanup.enter_context(without_active_team_overlay())
        cleanup.callback(restore_tmp_path_ownership, tmp_path)
        cleanup.callback(cleanup_session)
        daemon = LiveDaemon.launch(tmp_path, repo)
        cleanup.callback(daemon.stop)
        daemon.wait_started()

        manager.start_session(
            session,
            _build_runner_command(
                str(RUNNER),
                session,
                trigger,
                agent_role_config="default.yaml",
                is_main_role=role is AgentRole.COADVISOR,
            ),
        )
        workspace = Path(session.workspace_dir)
        conversation_id = wait_for_prompt(workspace, 0, marker)
        container_id = (workspace / "container.id").read_text().strip()
        assert container_id
        # A healthy runner is executing a real tool step when the pause arrives.
        wait_until(
            lambda: container_runs(container_id, sleep_command),
            "agent's in-progress tool step", timeout=240,
        )
        assert runner_lock.runner_alive(workspace) is True
        assert containers_mounting(workspace) == {container_id}
        refused_reset = run_cli_result(repo, "reset-conversation", "--session-id", sid, "--yes")
        assert refused_reset.returncode != 0
        assert conversation_state.current_epoch(
            conversation_state.read_state(workspace / "agent_conversations")
        ) == 0

        checkout = f"/workspace/project/{repo.rsplit('/', 1)[1]}"
        local_change = f".sciencehands-live-unpushed-{uuid.uuid4().hex}"
        subprocess.run(
            ["docker", "exec", container_id, "touch", f"{checkout}/{local_change}"],
            check=True, capture_output=True, text=True, timeout=30,
        )
        git_status = subprocess.run(
            [
                "docker", "exec", container_id, "git", "-C", checkout,
                "status", "--porcelain", "--", local_change,
            ],
            check=True, capture_output=True, text=True, timeout=30,
        )
        assert f"?? {local_change}" in git_status.stdout

        control_scope = () if issue_number is None else ("--issue", str(issue_number))
        run_cli(repo, "pause", *control_scope)
        # The active step finishes; then the pause is acknowledged.
        wait_until(
            lambda: not container_runs(container_id, sleep_command),
            "in-progress step to finish under pause", timeout=120,
        )
        assert wait_for_runner_status(workspace, "paused").get("status") == "paused"
        assert (workspace / "container.id").read_text().strip() == container_id
        assert containers_mounting(workspace) == {container_id}

        event_dir = workspace / "agent_conversations" / conversation_id / "events"
        settled_events = len(list(event_dir.glob("event-*.json")))
        daemon.wait_cycles(3)
        assert len(list(event_dir.glob("event-*.json"))) == settled_events, (
            "Agent kept executing steps after acknowledging pause"
        )

        followup = Trigger(
            kind="issue_comment",
            url=f"https://github.com/{repo}/issues/{issue}",
            title="Live pause/resume follow-up",
            body=(
                f"Respond with {followup_marker} and finish. Do not use tools, "
                "modify files, make GitHub changes, or delegate."
            ),
            actor="integration-test", key=followup_marker, repo=repo, number=issue,
        )
        inbox = workspace / "inbox"
        if role is AgentRole.COADVISOR:
            # Accepted work through the daemon's own queue; it must stay queued
            # while held and be delivered by the daemon on resume.
            control.spool_triggers(repo, [trigger_to_dict(followup)], owner_role="coadvisor")
        else:
            # An issue-scoped cosolver hold leaves the repo running, so a spooled
            # trigger would route to the coadvisor; follow-up work for an existing
            # cosolver arrives in its inbox.
            with control.lifecycle_lock(repo):
                registry.refresh()
                current_session = registry.get_by_id(sid)
                assert current_session is not None
                manager._enqueue_message(current_session, followup)
            assert len(list(inbox.glob("trigger_*.json"))) == 1

        # Bounded observation window: several daemon and runner poll intervals.
        daemon.wait_cycles(5)
        assert not any(
            followup_marker in event.read_text(errors="replace")
            for event in event_dir.glob("event-*.json")
        ), "Paused runner consumed queued follow-up work"
        assert len(list(event_dir.glob("event-*.json"))) == settled_events
        if role is AgentRole.COADVISOR:
            assert [item["key"] for item in control.read_spool(repo, owner_role="coadvisor")] == [
                followup_marker
            ], "Held daemon dropped or delivered queued follow-up work"
        else:
            assert len(list(inbox.glob("trigger_*.json"))) == 1, (
                "Paused runner removed queued follow-up work"
            )

        run_cli(repo, "resume", *control_scope)
        wait_for_prompt(workspace, 0, followup_marker)
        wait_for_progress(workspace, conversation_id)
        wait_until(lambda: not list(inbox.glob("trigger_*.json")), "follow-up inbox delivery")
        wait_until(
            lambda: not control.read_spool(repo, owner_role="coadvisor"),
            "follow-up spool acknowledgement",
        )
        assert (workspace / "container.id").read_text().strip() == container_id
        assert containers_mounting(workspace) == {container_id}
        assert runner_lock.runner_alive(workspace) is True
        git_status = subprocess.run(
            [
                "docker", "exec", container_id, "git", "-C", checkout,
                "status", "--porcelain", "--", local_change,
            ],
            check=True, capture_output=True, text=True, timeout=30,
        )
        assert f"?? {local_change}" in git_status.stdout

        run_cli(repo, "stop", *control_scope)

        def stopped() -> bool:
            registry.refresh()
            current = registry.get_by_id(sid)
            return current is not None and current.status is SessionStatus.STOPPED

        wait_until(stopped, "daemon-confirmed hard stop", timeout=45)
        assert not container_is_running(container_id)
        assert runner_lock.runner_alive(workspace) is False
        assert not tmux_session_exists(sanitize_tmux_name(sid))

        run_cli(repo, "resume", *control_scope)
        resumed_id = wait_for_prompt(workspace, 0, "NEW container with a FRESH clone")
        assert resumed_id == conversation_id
        wait_for_progress(workspace, resumed_id)
        new_container_id = (workspace / "container.id").read_text().strip()
        assert new_container_id and new_container_id != container_id
        assert container_is_running(new_container_id)
        assert containers_mounting(workspace) == {new_container_id}
        assert runner_lock.runner_alive(workspace) is True
        assert not container_is_running(container_id)
        assert tmux_session_exists(sanitize_tmux_name(sid))
        change_check = subprocess.run(
            ["docker", "exec", new_container_id, "test", "!", "-e", f"{checkout}/{local_change}"],
            capture_output=True, text=True, timeout=30,
        )
        assert change_check.returncode == 0, "Hard resume retained the old checkout-local change"
        events = list((workspace / "agent_conversations" / conversation_id / "events").glob("event-*.json"))
        history = "\n".join(event.read_text(errors="replace") for event in events)
        assert marker in history
        assert followup_marker in history


def test_live_swe_agent_soft_pause_resumes_the_same_one_shot_conversation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sciencehands.app.conversation_health import iter_events

    require_live_environment(REQUIRED_ENV)
    repo = os.environ["SCIENCEHANDS_LIVE_GH_REPO"]
    issue = int(os.environ["SCIENCEHANDS_LIVE_GH_ISSUE"])
    isolate_live_runtime(tmp_path, monkeypatch)

    registry = SessionRegistry()
    manager = SessionManager(registry=registry, max_cosolvers=1)
    sid = f"sh_test_pause_swe_{uuid.uuid4().hex}"
    session = AgentSession(
        session_id=sid, role=AgentRole.SWE_AGENT, repo=repo,
        tmux_session_name=sid, issue_number=issue,
    )
    marker = f"swe-pause-test-{uuid.uuid4().hex}"
    sleep_command = "sleep 43"
    trigger = Trigger(
        kind="swe_agent_task",
        url=f"https://github.com/{repo}/issues/{issue}",
        title="Live SWE-agent soft-pause test",
        body=(
            f"{marker}. Use a terminal to run exactly `{sleep_command}`, then respond "
            f"with {marker} and finish. Do not modify files, make GitHub changes, "
            "or delegate."
        ),
        actor="integration-test", key=marker, repo=repo, number=issue,
    )

    from contextlib import ExitStack

    def cleanup_session() -> None:
        registry.refresh()
        if registry.get_by_id(sid) is not None:
            manager.stop_session(sid)
        (tmp_path / "runs" / sid / "launch.sh").unlink(missing_ok=True)

    def release_issue_hold() -> None:
        if control.read_control(repo).effective(issue) is not control.RunMode.RUNNING:
            run_cli(repo, "resume", "--issue", str(issue))

    with ExitStack() as cleanup:
        cleanup.callback(restore_tmp_path_ownership, tmp_path)
        cleanup.callback(cleanup_session)
        cleanup.callback(release_issue_hold)
        daemon = LiveDaemon.launch(tmp_path, repo)
        cleanup.callback(daemon.stop)
        daemon.wait_started()

        manager.start_session(
            session,
            _build_runner_command(
                str(RUNNER), session, trigger, is_main_role=False,
            ),
        )
        workspace = Path(session.workspace_dir)
        conversation_id = wait_for_prompt(workspace, 0, marker)
        container_id = (workspace / "container.id").read_text().strip()
        assert container_id
        wait_until(
            lambda: container_runs(container_id, sleep_command),
            "SWE-agent's in-progress tool step", timeout=240,
        )

        run_cli(repo, "pause", "--issue", str(issue))
        status_path = workspace / "status.json"
        wait_until(
            lambda: status_path.is_file()
            and json.loads(status_path.read_text()).get("status") in {"pausing", "paused"},
            "SWE-agent to observe the pause request", timeout=20,
        )
        assert container_runs(container_id, sleep_command), (
            "Pause interrupted the SWE-agent's in-progress tool step"
        )
        assert json.loads(status_path.read_text()).get("status") == "pausing", (
            "SWE-agent reported a completed pause while its tool step was still running"
        )

        def step_finished_without_premature_pause() -> bool:
            if not container_runs(container_id, sleep_command):
                return True
            status = json.loads(status_path.read_text()).get("status")
            assert status != "paused", (
                "SWE-agent reported a completed pause while its tool step was still running"
            )
            return False

        wait_until(
            step_finished_without_premature_pause,
            "SWE-agent tool step to finish under pause", timeout=120,
        )
        wait_for_runner_status(workspace, "paused")
        assert runner_lock.runner_alive(workspace) is True
        assert containers_mounting(workspace) == {container_id}
        conv_dir = workspace / "agent_conversations" / conversation_id
        paused_event_ids = {event.get("id") for event in iter_events(conv_dir)}

        run_cli(repo, "resume", "--issue", str(issue))
        wait_for_runner_status(workspace, "running")
        assert (workspace / "container.id").read_text().strip() == container_id
        assert containers_mounting(workspace) == {container_id}
        wait_until(
            lambda: any(
                event.get("id") not in paused_event_ids
                and event.get("kind") == "ActionEvent"
                and event.get("source") == "agent"
                and (event.get("action") or {}).get("kind") == "FinishAction"
                and marker in json.dumps(event)
                for event in iter_events(conv_dir)
            ),
            "SWE-agent finish action after soft resume", timeout=240,
        )
        wait_until(
            lambda: (
                workspace / "status.json"
            ).is_file()
            and json.loads((workspace / "status.json").read_text()).get("status") == "stopped",
            "one-shot SWE-agent completion", timeout=240,
        )
        wait_until(
            lambda: runner_lock.runner_alive(workspace) is False,
            "one-shot SWE-agent runner exit", timeout=60,
        )
        assert not container_is_running(container_id)
        assert not containers_mounting(workspace)
        assert conversation_state.current_epoch(
            conversation_state.read_state(workspace / "agent_conversations")
        ) == 0
        events = list(iter_events(conv_dir))
        user_prompts = [
            event for event in events
            if event.get("kind") == "MessageEvent"
            and event.get("source") == "user"
            and marker in json.dumps(event)
        ]
        assert len(user_prompts) == 1, "Soft resume replayed the one-shot task"
        assert any(
            event.get("kind") == "ActionEvent"
            and event.get("source") == "agent"
            and (event.get("action") or {}).get("kind") == "FinishAction"
            and marker in json.dumps(event)
            for event in events
        ), "SWE-agent did not produce the requested post-resume response"


def test_live_crashed_runner_is_stopped_before_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    require_live_environment(REQUIRED_ENV)
    repo = os.environ["SCIENCEHANDS_LIVE_GH_REPO"]
    issue = int(os.environ["SCIENCEHANDS_LIVE_GH_ISSUE"])
    isolate_live_runtime(tmp_path, monkeypatch)

    registry = SessionRegistry()
    manager = SessionManager(registry=registry, max_cosolvers=1)
    sid = manager._main_session_id(repo)
    session = AgentSession(
        session_id=sid, role=AgentRole.COADVISOR, repo=repo, tmux_session_name=sid,
    )
    marker = f"crash-test-{uuid.uuid4().hex}"
    trigger = Trigger(
        kind="issue_created", url=f"https://github.com/{repo}/issues/{issue}",
        title="Live crashed-runner test",
        body=(
            f"{marker}. Run terminal command `sleep 180`, then finish. "
            "Do not modify files, make GitHub changes, or delegate."
        ),
        actor="integration-test", key=marker, repo=repo, number=issue,
    )

    from contextlib import ExitStack

    def cleanup_session() -> None:
        registry.refresh()
        if registry.get_by_id(sid) is not None:
            manager.stop_session(sid)
        (tmp_path / "runs" / sid / "launch.sh").unlink(missing_ok=True)

    with ExitStack() as cleanup:
        cleanup.callback(restore_tmp_path_ownership, tmp_path)
        cleanup.callback(cleanup_session)
        manager.start_session(
            session,
            _build_runner_command(str(RUNNER), session, trigger, is_main_role=True),
        )
        workspace = Path(session.workspace_dir)
        container_path = workspace / "container.id"
        runner_lock_path = workspace / runner_lock.LOCK_NAME

        def runner_started() -> bool:
            return container_path.is_file() and runner_lock_path.is_file()

        wait_until(runner_started, "runner started in agent-server container", timeout=120)
        container_id = container_path.read_text().strip()
        runner_pid = int(runner_lock_path.read_text().strip())
        assert container_is_running(container_id)
        if runner_lock.runner_alive(workspace) is True:
            os.kill(runner_pid, signal.SIGKILL)
        wait_until(
            lambda: runner_lock.runner_alive(workspace) is False,
            "test runner process exit",
        )
        daemon = LiveDaemon.launch(tmp_path, repo)
        cleanup.callback(daemon.stop)
        daemon.wait_started()

        def crashed() -> bool:
            registry.refresh()
            current = registry.get_by_id(sid)
            return current is not None and current.status is SessionStatus.CRASHED

        wait_until(crashed, "daemon-reported runner crash", timeout=60)
        crash_status = wait_for_runner_status(workspace, "crashed")
        assert crash_status.get("detail")
        assert container_is_running(container_id), "Runner crash also removed its container"

        run_cli(repo, "stop")

        def stopped() -> bool:
            registry.refresh()
            current = registry.get_by_id(sid)
            return current is not None and current.status is SessionStatus.STOPPED

        wait_until(stopped, "daemon-confirmed stop after runner crash", timeout=60)
        stopped_status = wait_for_runner_status(workspace, "stopped")
        assert "previous crash:" in stopped_status.get("detail", "")
        assert not container_is_running(container_id)
        assert runner_lock.runner_alive(workspace) is False
        assert not tmux_session_exists(sanitize_tmux_name(sid))

        run_cli(repo, "reset-conversation", "--session-id", sid, "--yes")
        state = conversation_state.read_state(workspace / "agent_conversations")
        assert conversation_state.current_epoch(state) == 1


def test_live_stop_handles_container_removed_before_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    require_live_environment(REQUIRED_ENV)
    repo = os.environ["SCIENCEHANDS_LIVE_GH_REPO"]
    issue = int(os.environ["SCIENCEHANDS_LIVE_GH_ISSUE"])
    isolate_live_runtime(tmp_path, monkeypatch)

    registry = SessionRegistry()
    manager = SessionManager(registry=registry, max_cosolvers=1)
    sid = manager._main_session_id(repo)
    session = AgentSession(
        session_id=sid, role=AgentRole.COADVISOR, repo=repo, tmux_session_name=sid,
    )
    marker = f"container-gone-test-{uuid.uuid4().hex}"
    trigger = Trigger(
        kind="issue_created", url=f"https://github.com/{repo}/issues/{issue}",
        title="Live missing-container test",
        body=(
            f"Respond with {marker} and finish. Do not use tools, modify files, "
            "make GitHub changes, or delegate."
        ),
        actor="integration-test", key=marker, repo=repo, number=issue,
    )

    from contextlib import ExitStack

    def cleanup_session() -> None:
        registry.refresh()
        if registry.get_by_id(sid) is not None:
            manager.stop_session(sid)
        (tmp_path / "runs" / sid / "launch.sh").unlink(missing_ok=True)

    with ExitStack() as cleanup:
        cleanup.callback(restore_tmp_path_ownership, tmp_path)
        cleanup.callback(cleanup_session)
        manager.start_session(
            session,
            _build_runner_command(str(RUNNER), session, trigger, is_main_role=True),
        )
        workspace = Path(session.workspace_dir)
        conversation_id = wait_for_prompt(workspace, 0, marker)
        wait_for_progress(workspace, conversation_id)
        wait_for_runner_status(workspace, "idle")
        container_id = (workspace / "container.id").read_text().strip()
        assert container_is_running(container_id)
        assert runner_lock.runner_alive(workspace) is True

        subprocess.run(
            ["docker", "rm", "--force", container_id],
            check=True, capture_output=True, text=True, timeout=30,
        )
        assert not container_is_running(container_id)
        assert runner_lock.runner_alive(workspace) is True

        # A missing container is not quiescence while its runner can replace it.
        early_reset = run_cli_result(repo, "reset-conversation", "--session-id", sid, "--yes")
        assert early_reset.returncode != 0
        assert conversation_state.current_epoch(
            conversation_state.read_state(workspace / "agent_conversations")
        ) == 0

        daemon = LiveDaemon.launch(tmp_path, repo)
        cleanup.callback(daemon.stop)
        daemon.wait_started()
        run_cli(repo, "stop")

        def stopped() -> bool:
            registry.refresh()
            current = registry.get_by_id(sid)
            return current is not None and current.status is SessionStatus.STOPPED

        wait_until(stopped, "daemon stopped runner with missing container", timeout=60)
        assert runner_lock.runner_alive(workspace) is False
        assert not tmux_session_exists(sanitize_tmux_name(sid))
        assert containers_mounting(workspace) == set(), "Runner created a replacement container"
        assert sid in control.read_control(repo).completed_stops
        run_cli(repo, "reset-conversation", "--session-id", sid, "--yes")
        state = conversation_state.read_state(workspace / "agent_conversations")
        assert conversation_state.current_epoch(state) == 1


@pytest.mark.parametrize("failure", ["inspect", "stop"])
def test_live_stop_failure_remains_pending_until_retry(
    failure: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    require_live_environment(REQUIRED_ENV)
    repo = os.environ["SCIENCEHANDS_LIVE_GH_REPO"]
    issue = int(os.environ["SCIENCEHANDS_LIVE_GH_ISSUE"])
    isolate_live_runtime(tmp_path, monkeypatch)

    registry = SessionRegistry()
    manager = SessionManager(registry=registry, max_cosolvers=1)
    sid = manager._main_session_id(repo)
    session = AgentSession(
        session_id=sid, role=AgentRole.COADVISOR, repo=repo, tmux_session_name=sid,
    )
    marker = f"stop-failure-{uuid.uuid4().hex}"
    trigger = Trigger(
        kind="issue_created", url=f"https://github.com/{repo}/issues/{issue}",
        title="Live stop-failure test",
        body=(
            f"Respond with {marker} and finish. Do not use tools, modify files, "
            "make GitHub changes, or delegate."
        ),
        actor="integration-test", key=marker, repo=repo, number=issue,
    )

    from contextlib import ExitStack

    def cleanup_session() -> None:
        registry.refresh()
        if registry.get_by_id(sid) is not None:
            manager.stop_session(sid)
        (tmp_path / "runs" / sid / "launch.sh").unlink(missing_ok=True)

    with ExitStack() as cleanup:
        cleanup.callback(restore_tmp_path_ownership, tmp_path)
        cleanup.callback(cleanup_session)
        manager.start_session(
            session,
            _build_runner_command(str(RUNNER), session, trigger, is_main_role=True),
        )
        workspace = Path(session.workspace_dir)
        conversation_id = wait_for_prompt(workspace, 0, marker)
        wait_for_progress(workspace, conversation_id)
        wait_for_runner_status(workspace, "idle")
        container_id = (workspace / "container.id").read_text().strip()
        assert container_is_running(container_id)

        bin_dir = tmp_path / "docker-fault-bin"
        bin_dir.mkdir()
        allow_file = tmp_path / "docker-fault-allow"
        docker_path = shutil.which("docker")
        assert docker_path
        wrapper = bin_dir / "docker"
        wrapper.write_text(
            "#!/bin/sh\n"
            "target_found=0\n"
            'for arg do\n'
            '  if [ "$arg" = "$SCIENCEHANDS_LIVE_DOCKER_TARGET" ] || '
            '[ "$arg" = "$SCIENCEHANDS_LIVE_DOCKER_TARGET_NAME" ]; then target_found=1; fi\n'
            'done\n'
            'if [ "$1" = "$SCIENCEHANDS_LIVE_DOCKER_FAIL_COMMAND" ] '
            '&& [ "$target_found" -eq 1 ] && [ ! -e "$SCIENCEHANDS_LIVE_DOCKER_ALLOW_FILE" ]; then\n'
            '  echo "injected test-owned Docker failure" >&2\n'
            "  exit 125\n"
            "fi\n"
            f"exec {shlex.quote(docker_path)} \"$@\"\n"
        )
        wrapper.chmod(0o755)
        fault_env = {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "SCIENCEHANDS_LIVE_DOCKER_TARGET": container_id,
            "SCIENCEHANDS_LIVE_DOCKER_TARGET_NAME": container_name(container_id),
            "SCIENCEHANDS_LIVE_DOCKER_FAIL_COMMAND": failure,
            "SCIENCEHANDS_LIVE_DOCKER_ALLOW_FILE": str(allow_file),
        }
        daemon = LiveDaemon.launch(tmp_path, repo, extra_env=fault_env)
        cleanup.callback(daemon.stop)
        daemon.wait_started()
        run_cli(repo, "stop")

        def pending() -> bool:
            state = control.read_control(repo)
            return sid in state.pending_stops

        wait_until(pending, f"{failure} failure recorded as pending stop", timeout=60)
        state = control.read_control(repo)
        assert sid not in state.completed_stops
        assert container_is_running(container_id)
        # Failed teardown keeps the handles needed to retry it.
        assert (workspace / "container.id").read_text().strip() == container_id
        registry.refresh()
        assert registry.get_by_id(sid) is not None
        assert registry.get_by_id(sid).status is not SessionStatus.STOPPED
        pending_revision = state.revision
        run_cli(repo, "pause")
        paused_state = control.read_control(repo)
        assert paused_state.mode is control.RunMode.PAUSED
        assert paused_state.revision > pending_revision
        assert sid in paused_state.pending_stops

        # Reset sees the same Docker fault: an unknown observation must refuse
        # (and say so), not be read as "no container".
        with temporary_environment(**fault_env):
            failed_reset = run_cli_result(repo, "reset-conversation", "--session-id", sid, "--yes")
        assert failed_reset.returncode != 0
        assert "reset to epoch" not in failed_reset.stdout
        if failure == "inspect":
            assert "injected test-owned Docker failure" in failed_reset.stdout + failed_reset.stderr
        assert conversation_state.current_epoch(
            conversation_state.read_state(workspace / "agent_conversations")
        ) == 0
        assert sid in control.read_control(repo).pending_stops

        # A default start releases ordinary holds but must preserve the
        # unfinished stop, and must not relaunch the session.
        daemon.stop()
        daemon = LiveDaemon.launch_from_cli(tmp_path, repo, keep_hold=False, extra_env=fault_env)
        cleanup.callback(daemon.stop)
        daemon.wait_started()
        daemon.wait_cycles(3)
        assert "preserving incomplete stop/reset hold" in daemon.log()
        assert sid in control.read_control(repo).pending_stops
        assert sid not in control.read_control(repo).completed_stops
        assert containers_mounting(workspace) == {container_id}
        mode_after_start = control.read_control(repo).mode

        allow_file.touch()

        def completed() -> bool:
            state = control.read_control(repo)
            registry.refresh()
            current = registry.get_by_id(sid)
            return (
                sid not in state.pending_stops
                and sid in state.completed_stops
                and current is not None
                and current.status is SessionStatus.STOPPED
            )

        wait_until(completed, "retry completed owned-resource teardown", timeout=60)
        # Stop completion must not overwrite the newer operator mode.
        assert control.read_control(repo).mode is mode_after_start
        assert containers_mounting(workspace) == set()
        assert not container_is_running(container_id)
        assert not tmux_session_exists(sanitize_tmux_name(sid))
        run_cli(repo, "reset-conversation", "--session-id", sid, "--yes")
        state = conversation_state.read_state(workspace / "agent_conversations")
        assert conversation_state.current_epoch(state) == 1


def test_live_completed_swe_task_is_not_replayed_after_reset_and_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    require_live_environment(REQUIRED_ENV)
    repo = os.environ["SCIENCEHANDS_LIVE_GH_REPO"]
    issue = int(os.environ["SCIENCEHANDS_LIVE_GH_ISSUE"])
    isolate_live_runtime(tmp_path, monkeypatch)

    registry = SessionRegistry()
    manager = SessionManager(registry=registry, max_cosolvers=1)
    sid = f"sh_test_completed_swe_{uuid.uuid4().hex}"
    session = AgentSession(
        session_id=sid, role=AgentRole.SWE_AGENT, repo=repo,
        tmux_session_name=sid, issue_number=issue,
    )
    marker = f"completed-swe-{uuid.uuid4().hex}"
    trigger = Trigger(
        kind="swe_agent_task", url=f"https://github.com/{repo}/issues/{issue}",
        title="Live completed SWE task",
        body=(
            f"Respond with {marker} and finish. Do not use tools, modify files, "
            "make GitHub changes, or delegate."
        ),
        actor="integration-test", key=marker, repo=repo, number=issue,
    )

    from contextlib import ExitStack

    def cleanup_session() -> None:
        registry.refresh()
        if registry.get_by_id(sid) is not None:
            manager.stop_session(sid)
        (tmp_path / "runs" / sid / "launch.sh").unlink(missing_ok=True)

    with ExitStack() as cleanup:
        cleanup.callback(restore_tmp_path_ownership, tmp_path)
        cleanup.callback(cleanup_session)
        daemon = LiveDaemon.launch(tmp_path, repo)
        cleanup.callback(daemon.stop)
        daemon.wait_started()
        manager.start_session(
            session,
            _build_runner_command(str(RUNNER), session, trigger, is_main_role=False),
        )
        workspace = Path(session.workspace_dir)
        conversation_id = wait_for_prompt(workspace, 0, marker)
        wait_for_progress(workspace, conversation_id)
        wait_for_runner_status(workspace, "stopped")

        def retired() -> bool:
            registry.refresh()
            current = registry.get_by_id(sid)
            return current is not None and current.status is SessionStatus.STOPPED

        wait_until(retired, "completed SWE session retirement")
        assert not runner_lock.runner_alive(workspace)
        assert not control.read_control(repo).stopped_sessions

        run_cli(repo, "reset-conversation", "--session-id", sid, "--yes")
        state = conversation_state.read_state(workspace / "agent_conversations")
        assert conversation_state.current_epoch(state) == 1
        assert (workspace / "agent_conversations" / conversation_id).is_dir()
        run_cli(repo, "resume", "--issue", str(issue))
        daemon.wait_cycles(3)
        assert not control.read_control(repo).stopped_sessions
        assert not runner_lock.runner_alive(workspace)
        assert not container_is_running((workspace / "container.id").read_text().strip())
        registry.refresh()
        assert registry.get_by_id(sid).status is SessionStatus.STOPPED
        assert conversation_state.current_epoch(
            conversation_state.read_state(workspace / "agent_conversations")
        ) == 1
        assert not (workspace / "agent_conversations" / uuid.uuid5(
            uuid.NAMESPACE_URL, conversation_state.conversation_key(sid, 1)
        ).hex).exists(), "Resume replayed the completed SWE task into a new conversation"


def test_live_closed_cosolver_issue_is_not_replayed_after_reset_and_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if os.getenv("SCIENCEHANDS_LIVE_ALLOW_ISSUE_MUTATION") != "YES":
        pytest.skip(
            "Set SCIENCEHANDS_LIVE_ALLOW_ISSUE_MUTATION=YES to temporarily close "
            "and restore the designated live test issue"
        )
    require_live_environment(REQUIRED_ENV, executables=("docker", "tmux", "gh"))
    repo = os.environ["SCIENCEHANDS_LIVE_GH_REPO"]
    issue = int(os.environ["SCIENCEHANDS_LIVE_GH_ISSUE"])
    state_result = subprocess.run(
        ["gh", "issue", "view", str(issue), "--repo", repo, "--json", "state", "--jq", ".state"],
        check=True, capture_output=True, text=True, timeout=30,
    )
    if state_result.stdout.strip() != "OPEN":
        pytest.skip(f"Designated issue #{issue} must be open before the close/retire scenario")
    isolate_live_runtime(tmp_path, monkeypatch)

    registry = SessionRegistry()
    manager = SessionManager(registry=registry, max_cosolvers=1)
    sid = f"sh_test_closed_cosolver_{uuid.uuid4().hex}"
    session = AgentSession(
        session_id=sid, role=AgentRole.COSOLVER, repo=repo,
        tmux_session_name=sid, issue_number=issue,
    )
    marker = f"closed-cosolver-{uuid.uuid4().hex}"
    trigger = Trigger(
        kind="cosolver_task", url=f"https://github.com/{repo}/issues/{issue}",
        title="Live closed-issue cosolver",
        body=(
            f"Respond with {marker} and finish. Do not use tools, modify files, "
            "make GitHub changes, or delegate."
        ),
        actor="integration-test", key=marker, repo=repo, number=issue,
    )

    from contextlib import ExitStack

    issue_closed = False

    def reopen_issue() -> None:
        if not issue_closed:
            return
        subprocess.run(
            ["gh", "issue", "reopen", str(issue), "--repo", repo],
            check=True, capture_output=True, text=True, timeout=30,
        )

    def cleanup_session() -> None:
        registry.refresh()
        if registry.get_by_id(sid) is not None:
            manager.stop_session(sid)
        (tmp_path / "runs" / sid / "launch.sh").unlink(missing_ok=True)

    with ExitStack() as cleanup:
        cleanup.enter_context(without_active_team_overlay())
        cleanup.callback(restore_tmp_path_ownership, tmp_path)
        cleanup.callback(reopen_issue)
        cleanup.callback(cleanup_session)
        daemon = LiveDaemon.launch(tmp_path, repo)
        cleanup.callback(daemon.stop)
        daemon.wait_started()
        manager.start_session(
            session,
            _build_runner_command(
                str(RUNNER),
                session,
                trigger,
                agent_role_config="default.yaml",
                is_main_role=False,
            ),
        )
        workspace = Path(session.workspace_dir)
        conversation_id = wait_for_prompt(workspace, 0, marker)
        wait_for_progress(workspace, conversation_id)
        wait_for_runner_status(workspace, "idle")
        container_id = (workspace / "container.id").read_text().strip()

        subprocess.run(
            ["gh", "issue", "close", str(issue), "--repo", repo],
            check=True, capture_output=True, text=True, timeout=30,
        )
        issue_closed = True

        def retired() -> bool:
            registry.refresh()
            current = registry.get_by_id(sid)
            return current is not None and current.status is SessionStatus.STOPPED

        wait_until(retired, "daemon observed the closed issue and retired its cosolver", timeout=120)
        assert not control.read_control(repo).stopped_sessions
        assert not runner_lock.runner_alive(workspace)
        assert not container_is_running(container_id)

        run_cli(repo, "reset-conversation", "--session-id", sid, "--yes")
        state = conversation_state.read_state(workspace / "agent_conversations")
        assert conversation_state.current_epoch(state) == 1
        assert (workspace / "agent_conversations" / conversation_id).is_dir()
        run_cli(repo, "resume", "--issue", str(issue))
        daemon.wait_cycles(3)
        assert not control.read_control(repo).stopped_sessions
        assert not runner_lock.runner_alive(workspace)
        assert not tmux_session_exists(sanitize_tmux_name(sid))
        assert not container_is_running(container_id)
        registry.refresh()
        assert registry.get_by_id(sid).status is SessionStatus.STOPPED
        assert not (workspace / "agent_conversations" / uuid.uuid5(
            uuid.NAMESPACE_URL, conversation_state.conversation_key(sid, 1)
        ).hex).exists(), "Resume replayed the closed-issue cosolver into a new conversation"
