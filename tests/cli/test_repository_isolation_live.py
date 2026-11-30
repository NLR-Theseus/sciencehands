"""Live isolation check for clearing one repo in a shared runtime."""

from __future__ import annotations

import os
from pathlib import Path
import uuid

import pytest

from sciencehands.app import control, runner_lock
from sciencehands.app.app import _build_runner_command
from sciencehands.app.data_models import AgentRole, AgentSession, Trigger
from sciencehands.app.session_manager import SessionManager, SessionRegistry
from tests.live_support import (
    RUNNER,
    LiveDaemon,
    container_is_running,
    isolate_live_runtime,
    require_live_environment,
    restore_tmp_path_ownership,
    wait_for_progress,
    wait_for_prompt,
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
    "SCIENCEHANDS_LIVE_GH_SECOND_REPO",
    "SCIENCEHANDS_AGENT_SERVER_IMAGE",
    "GH_TOKEN",
    "LLM_MODEL",
    "LLM_API_KEY",
    "LLM_BASE_URL",
)


def test_live_clear_sessions_preserves_a_second_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if os.getenv("SCIENCEHANDS_LIVE_ALLOW_MULTI_REPO_CLEAR") != "YES":
        pytest.skip(
            "Set SCIENCEHANDS_LIVE_ALLOW_MULTI_REPO_CLEAR=YES and designate "
            "SCIENCEHANDS_LIVE_GH_SECOND_REPO for the two-repository isolation test"
        )
    require_live_environment(REQUIRED_ENV)
    target_repo = os.environ["SCIENCEHANDS_LIVE_GH_REPO"]
    second_repo = os.environ["SCIENCEHANDS_LIVE_GH_SECOND_REPO"]
    if target_repo.lower() == second_repo.lower():
        pytest.fail("The isolation test requires two distinct disposable repositories")
    isolate_live_runtime(tmp_path, monkeypatch)

    registry = SessionRegistry()
    manager = SessionManager(registry=registry, max_cosolvers=1)
    sessions = []
    started_sessions = []

    def cleanup_sessions() -> None:
        registry.refresh()
        for session in started_sessions:
            if registry.get_by_id(session.session_id) is not None:
                manager.stop_session(session.session_id)
            (tmp_path / "runs" / session.session_id / "launch.sh").unlink(missing_ok=True)

    try:
        for repo in (target_repo, second_repo):
            sid = manager._main_session_id(repo)
            session = AgentSession(
                session_id=sid, role=AgentRole.COADVISOR,
                repo=repo, tmux_session_name=sid,
            )
            marker = f"repo-isolation-{uuid.uuid4().hex}"
            trigger = Trigger(
                kind="resumed", url="", title="Live repository isolation check",
                body=(
                    f"Respond with {marker} and finish. Do not use tools, modify files, "
                    "make GitHub changes, or delegate."
                ),
                actor="integration-test", key=marker, repo=repo,
            )
            manager.start_session(
                session,
                _build_runner_command(str(RUNNER), session, trigger, is_main_role=True),
            )
            started_sessions.append(session)
            workspace = Path(session.workspace_dir)
            conversation_id = wait_for_prompt(workspace, 0, marker)
            wait_for_progress(workspace, conversation_id)
            container_id = (workspace / "container.id").read_text().strip()
            assert container_is_running(container_id)
            assert runner_lock.runner_alive(workspace) is True
            sessions.append((session, marker, workspace, conversation_id, container_id))
    except BaseException:
        cleanup_sessions()
        restore_tmp_path_ownership(tmp_path)
        raise

    from contextlib import ExitStack

    with ExitStack() as cleanup:
        cleanup.callback(restore_tmp_path_ownership, tmp_path)
        cleanup.callback(cleanup_sessions)
        daemon = LiveDaemon.launch_from_cli(
            tmp_path, target_repo, keep_hold=False, extra_args=("--clear-sessions",),
        )
        cleanup.callback(daemon.stop)
        daemon.wait_started()

        target_session, _, target_workspace, _, target_container = sessions[0]
        second_session, second_marker, second_workspace, second_id, second_container = sessions[1]
        registry.refresh()
        assert registry.get_by_id(target_session.session_id) is None
        assert not target_workspace.exists()
        assert not container_is_running(target_container)
        assert runner_lock.runner_alive(target_workspace) is None

        assert registry.get_by_id(second_session.session_id) is not None
        assert second_workspace.is_dir()
        assert container_is_running(second_container)
        assert runner_lock.runner_alive(second_workspace) is True
        assert (second_workspace / "agent_conversations" / second_id).is_dir()
        assert control.read_control(second_repo).mode is control.RunMode.RUNNING

        followup_marker = f"repo-isolation-followup-{uuid.uuid4().hex}"
        followup = Trigger(
            kind="resumed", url="", title="Repository isolation follow-up",
            body=(
                f"Respond with {followup_marker} and finish. Do not use tools, "
                "modify files, make GitHub changes, or delegate."
            ),
            actor="integration-test", key=followup_marker, repo=second_repo,
        )
        with control.lifecycle_lock(second_repo):
            registry.refresh()
            current = registry.get_by_id(second_session.session_id)
            assert current is not None
            manager._enqueue_message(current, followup)
        wait_for_prompt(second_workspace, 0, followup_marker)
        wait_for_progress(second_workspace, second_id)
        assert container_is_running(second_container)
        assert (second_workspace / "container.id").read_text().strip() == second_container
        assert runner_lock.runner_alive(second_workspace) is True
