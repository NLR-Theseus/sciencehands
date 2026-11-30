"""Live daemon role-lock and shared-registry ownership checks."""

from __future__ import annotations

from contextlib import ExitStack
import os
from pathlib import Path
import shlex
import shutil
import uuid

import pytest

from sciencehands.app import control
from sciencehands.app.app import _build_runner_command
from sciencehands.app.data_models import AgentRole, AgentSession, SessionStatus, Trigger
from sciencehands.app.session_manager import SessionManager, SessionRegistry
from tests.live_support import (
    RUNNER,
    LiveDaemon,
    container_name,
    containers_mounting,
    isolate_live_runtime,
    require_live_environment,
    restore_tmp_path_ownership,
    run_cli,
    stop_registered_sessions,
    wait_for_progress,
    wait_for_prompt,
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


def test_live_daemon_roles_have_independent_ownership_and_registry_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    require_live_environment(REQUIRED_ENV)
    repo = os.environ["SCIENCEHANDS_LIVE_GH_REPO"]
    isolate_live_runtime(tmp_path, monkeypatch)

    registry = SessionRegistry()
    coadvisor_manager = SessionManager("coadvisor", registry=registry, max_cosolvers=0)
    simulated_manager = SessionManager(
        "simulated_research_advisor", registry=registry, max_cosolvers=0,
    )
    coadvisor = AgentSession(
        session_id=coadvisor_manager._main_session_id(repo),
        role=AgentRole.COADVISOR, repo=repo, tmux_session_name="stopped-coadvisor",
        status=SessionStatus.STOPPED,
    )
    simulated = AgentSession(
        session_id=simulated_manager._main_session_id(repo),
        role=AgentRole.SIMULATED_RESEARCH_ADVISOR, repo=repo,
        tmux_session_name="stopped-simulated-advisor", status=SessionStatus.STOPPED,
    )
    registry.register(coadvisor)
    registry.register(simulated)

    with ExitStack() as cleanup:
        cleanup.callback(restore_tmp_path_ownership, tmp_path)
        first = LiveDaemon.launch(tmp_path, repo, role="coadvisor")
        cleanup.callback(first.stop)
        first.wait_started()

        second = LiveDaemon.launch(tmp_path, repo, role="simulated_research_advisor")
        cleanup.callback(second.stop)
        second.wait_started()
        assert first.process.poll() is None
        assert second.process.poll() is None

        duplicate = LiveDaemon.launch(tmp_path, repo, role="coadvisor")
        try:
            wait_until(
                lambda: duplicate.process.poll() is not None,
                "duplicate coadvisor daemon refusal",
            )
            assert duplicate.process.returncode != 0
            assert "owned by another process" in duplicate.log(), (
                "Duplicate daemon exited, but not because ownership was refused"
            )
            assert first.process.poll() is None
            assert second.process.poll() is None
        finally:
            duplicate.stop()

        # Both owners keep rewriting the shared registry each cycle.
        first.wait_cycles(3)
        second.wait_cycles(3)
        registry.refresh()
        assert registry.get_by_id(coadvisor.session_id) is not None
        assert registry.get_by_id(simulated.session_id) is not None


def test_live_control_requests_during_stop_teardown_survive_bookkeeping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    require_live_environment(REQUIRED_ENV)
    repo = os.environ["SCIENCEHANDS_LIVE_GH_REPO"]
    issue = int(os.environ["SCIENCEHANDS_LIVE_GH_ISSUE"])
    isolate_live_runtime(tmp_path, monkeypatch)

    registry = SessionRegistry()
    manager = SessionManager(registry=registry, max_cosolvers=1)
    simulated_manager = SessionManager(
        "simulated_research_advisor", registry=registry, max_cosolvers=0,
    )
    simulated = AgentSession(
        session_id=simulated_manager._main_session_id(repo),
        role=AgentRole.SIMULATED_RESEARCH_ADVISOR, repo=repo,
        tmux_session_name="stopped-simulated-advisor", status=SessionStatus.STOPPED,
    )
    registry.register(simulated)

    sid = manager._main_session_id(repo)
    session = AgentSession(
        session_id=sid, role=AgentRole.COADVISOR, repo=repo, tmux_session_name=sid,
    )
    marker = f"stop-overlap-{uuid.uuid4().hex}"
    trigger = Trigger(
        kind="issue_created", url=f"https://github.com/{repo}/issues/{issue}",
        title="Live stop/control overlap",
        body=(
            f"Respond with {marker} and finish. Do not use tools, modify files, "
            "make GitHub changes, or delegate."
        ),
        actor="integration-test", key=marker, repo=repo, number=issue,
    )

    with ExitStack() as cleanup:
        cleanup.callback(restore_tmp_path_ownership, tmp_path)
        cleanup.callback(stop_registered_sessions, tmp_path, repo)
        manager.start_session(
            session, _build_runner_command(str(RUNNER), session, trigger, is_main_role=True),
        )
        workspace = Path(session.workspace_dir)
        conversation_id = wait_for_prompt(workspace, 0, marker)
        wait_for_progress(workspace, conversation_id)
        container_id = (workspace / "container.id").read_text().strip()

        # Barrier at the teardown boundary: the daemon's `docker stop` for this
        # test-owned container blocks until the test releases it.
        bin_dir = tmp_path / "docker-barrier-bin"
        bin_dir.mkdir()
        entered = tmp_path / "docker-stop-entered"
        release = tmp_path / "docker-stop-release"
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
            'if [ "$1" = "stop" ] && [ "$target_found" -eq 1 ]; then\n'
            '  touch "$SCIENCEHANDS_LIVE_DOCKER_ENTERED"\n'
            "  i=0\n"
            '  while [ ! -e "$SCIENCEHANDS_LIVE_DOCKER_RELEASE" ] && [ "$i" -lt 1800 ]; do\n'
            "    sleep 0.1; i=$((i+1))\n"
            "  done\n"
            "fi\n"
            f"exec {shlex.quote(docker_path)} \"$@\"\n"
        )
        wrapper.chmod(0o755)
        cleanup.callback(release.touch)

        coadvisor_daemon = LiveDaemon.launch(
            tmp_path, repo,
            extra_env={
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "SCIENCEHANDS_LIVE_DOCKER_TARGET": container_id,
                "SCIENCEHANDS_LIVE_DOCKER_TARGET_NAME": container_name(container_id),
                "SCIENCEHANDS_LIVE_DOCKER_ENTERED": str(entered),
                "SCIENCEHANDS_LIVE_DOCKER_RELEASE": str(release),
            },
        )
        cleanup.callback(coadvisor_daemon.stop)
        coadvisor_daemon.wait_started()
        simulated_daemon = LiveDaemon.launch(tmp_path, repo, role="simulated_research_advisor")
        cleanup.callback(simulated_daemon.stop)
        simulated_daemon.wait_started()

        run_cli(repo, "stop")
        wait_until(entered.exists, "daemon entered owned-container teardown", timeout=60)
        during = control.read_control(repo)
        assert sid in during.pending_stops

        # Operator requests recorded while teardown is in progress; each must
        # be acknowledged promptly, not wait for the lifecycle operation.
        held_issues = [issue + 1000 + n for n in range(4)]
        revisions = []
        for number in held_issues:
            run_cli(repo, "pause", "--issue", str(number))
            revisions.append(control.read_control(repo).revision)
        assert revisions == sorted(revisions) and len(set(revisions)) == len(revisions)
        assert not release.exists()

        release.touch()

        def stopped() -> bool:
            state = control.read_control(repo)
            return sid in state.completed_stops and sid not in state.pending_stops

        wait_until(stopped, "stop bookkeeping after overlapping requests", timeout=90)
        final = control.read_control(repo)
        assert final.revision > revisions[-1]
        for number in held_issues:
            assert final.issues.get(number) is control.RunMode.PAUSED, (
                f"Stop bookkeeping erased the acknowledged hold on #{number}"
            )
        assert final.mode is control.RunMode.STOPPED
        assert sid in final.stopped_sessions, "Stop bookkeeping lost the resume record"
        assert containers_mounting(workspace) == set()

        coadvisor_daemon.wait_cycles(2)
        simulated_daemon.wait_cycles(2)
        registry.refresh()
        assert registry.get_by_id(sid).status is SessionStatus.STOPPED
        assert registry.get_by_id(simulated.session_id) is not None
        assert coadvisor_daemon.process.poll() is None
        assert simulated_daemon.process.poll() is None
