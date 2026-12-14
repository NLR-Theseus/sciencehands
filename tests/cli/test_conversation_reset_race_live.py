"""L9: conversation-reset races and invalid state against real CLI processes.

The serialization and invalid-state cases need only real CLI subprocesses and
the real lifecycle lock. Resume-during-confirmation additionally needs a live
daemon, runner, and agent-server container (see REQUIRED_ENV).
"""

from __future__ import annotations

from contextlib import ExitStack
import json
import os
from pathlib import Path
import pty
import select
import subprocess
import sys
import time
import uuid

import pytest

from sciencehands.app import control, conversation_state, runner_lock
from sciencehands.app.app import _build_runner_command
from sciencehands.app.data_models import AgentRole, AgentSession, SessionStatus, Trigger
from sciencehands.app.session_manager import (
    SessionManager, SessionRegistry, sanitize_tmux_name, tmux_session_exists,
)
from tests.live_support import (
    ROOT,
    RUNNER,
    LiveDaemon,
    container_is_running,
    isolate_live_runtime,
    lifecycle_lock_path,
    require_live_environment,
    restore_tmp_path_ownership,
    run_cli,
    run_cli_result,
    wait_for_flock_waiters,
    wait_for_process_output,
    wait_for_progress,
    wait_for_prompt,
    wait_until,
)


pytestmark = pytest.mark.integration
REPO = "NLR-Theseus/sciencehands-lifecycle-reset-tests"
LIVE_ENV = (
    "SCIENCEHANDS_LIVE_GH_REPO",
    "SCIENCEHANDS_LIVE_GH_ISSUE",
    "SCIENCEHANDS_AGENT_SERVER_IMAGE",
    "GH_TOKEN",
    "LLM_MODEL",
    "LLM_API_KEY",
    "LLM_BASE_URL",
)


def _stopped_session(
    repo: str, workspace: Path, registry: SessionRegistry,
) -> tuple[str, Path, str]:
    sid = f"sh_test_reset_race_{uuid.uuid4().hex}"
    session = AgentSession(
        session_id=sid, role=AgentRole.COADVISOR, repo=repo,
        tmux_session_name=sid, status=SessionStatus.STOPPED,
        workspace_dir=str(workspace),
    )
    registry.register(session)

    conv_root = workspace / conversation_state.CONVERSATIONS_DIRNAME
    conversation_state.write_state(
        conv_root, epoch=0, spec_fields={"llm_model": "live-reset-test"},
    )
    conversation_id = uuid.uuid5(
        uuid.NAMESPACE_URL, conversation_state.conversation_key(sid, 0)
    ).hex
    events = conv_root / conversation_id / "events"
    events.mkdir(parents=True)
    (events / "event-00000-test.json").write_text(json.dumps({
        "kind": "MessageEvent", "source": "user", "id": "test-history",
    }))
    return sid, conv_root, conversation_id


def _reset_process(repo: str, *selector: str) -> tuple[subprocess.Popen[bytes], int]:
    master, slave = pty.openpty()
    process = subprocess.Popen(
        [sys.executable, "-m", "sciencehands.cli", "reset-conversation", "--repo", repo, *selector],
        cwd=ROOT, env=os.environ.copy(), stdin=slave, stdout=slave, stderr=slave,
    )
    os.close(slave)
    return process, master


def _drain(process: subprocess.Popen[bytes], output_fd: int, prior: bytes = b"") -> bytes:
    """Wait for exit and return everything the process wrote to its terminal."""
    output = bytearray(prior)
    deadline = time.monotonic() + 60
    while True:
        remaining = max(0.0, deadline - time.monotonic())
        readable, _, _ = select.select([output_fd], [], [], min(0.1, remaining))
        if readable:
            try:
                chunk = os.read(output_fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            output.extend(chunk)
            continue
        if process.poll() is not None:
            break
        if time.monotonic() >= deadline:
            raise subprocess.TimeoutExpired(process.args, 60)
    process.wait(timeout=5)
    return bytes(output)


def _close_interactive(process: subprocess.Popen[bytes], output_fd: int) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
    os.close(output_fd)


@pytest.mark.docker
def test_contending_resets_commit_once_and_refuse_the_unconfirmed_epoch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    require_live_environment((), executables=("docker",))
    isolate_live_runtime(tmp_path, monkeypatch)
    registry = SessionRegistry()
    sid, conv_root, conversation_id = _stopped_session(
        REPO, tmp_path / "runs" / f"reset-{uuid.uuid4().hex}", registry,
    )

    first, first_fd = _reset_process(REPO, "--session-id", sid)
    second, second_fd = _reset_process(REPO, "--session-id", sid)
    try:
        first_prompt = wait_for_process_output(
            first, b"retire conversation epoch 0?", output_fd=first_fd,
        )
        second_prompt = wait_for_process_output(
            second, b"retire conversation epoch 0?", output_fd=second_fd,
        )
        assert b"epoch     0 -> 1" in first_prompt
        assert b"epoch     0 -> 1" in second_prompt

        # Barrier: both confirmed resets must be blocked on the real lifecycle
        # lock at the same time, so their commits genuinely contend.
        lock_path = lifecycle_lock_path(REPO)
        with control.lifecycle_lock(REPO):
            os.write(first_fd, b"y\n")
            os.write(second_fd, b"y\n")
            wait_for_flock_waiters(lock_path, {first.pid, second.pid})
        outputs = {
            first.pid: (first, _drain(first, first_fd, first_prompt)),
            second.pid: (second, _drain(second, second_fd, second_prompt)),
        }
    finally:
        _close_interactive(first, first_fd)
        _close_interactive(second, second_fd)

    committed = [out for proc, out in outputs.values() if proc.returncode == 0]
    refused = [out for proc, out in outputs.values() if proc.returncode != 0]
    assert len(committed) == 1 and len(refused) == 1, outputs
    assert b"reset to epoch 1" in committed[0]
    assert b"epoch changed from 0 to 1" in refused[0]
    assert b"reset to epoch" not in refused[0]

    state = conversation_state.read_state(conv_root)
    assert conversation_state.current_epoch(state) == 1
    assert [(e["from_epoch"], e["to_epoch"]) for e in state["resets"]] == [(0, 1)]
    assert (conv_root / conversation_id / "events").is_dir()


@pytest.mark.docker
@pytest.mark.network
@pytest.mark.llm
@pytest.mark.slow
def test_live_resume_during_reset_confirmation_refuses_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    require_live_environment(LIVE_ENV)
    repo = os.environ["SCIENCEHANDS_LIVE_GH_REPO"]
    issue = int(os.environ["SCIENCEHANDS_LIVE_GH_ISSUE"])
    isolate_live_runtime(tmp_path, monkeypatch)

    registry = SessionRegistry()
    manager = SessionManager(registry=registry, max_cosolvers=1)
    sid = manager._main_session_id(repo)
    session = AgentSession(
        session_id=sid, role=AgentRole.COADVISOR, repo=repo, tmux_session_name=sid,
    )
    marker = f"reset-confirm-race-{uuid.uuid4().hex}"
    trigger = Trigger(
        kind="issue_created", url=f"https://github.com/{repo}/issues/{issue}",
        title="Live reset-confirmation race",
        body=(
            f"Respond with {marker} and finish. Do not use tools, modify files, "
            "make GitHub changes, or delegate."
        ),
        actor="integration-test", key=marker, repo=repo, number=issue,
    )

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
            session, _build_runner_command(str(RUNNER), session, trigger, is_main_role=True),
        )
        workspace = Path(session.workspace_dir)
        conv_root = workspace / conversation_state.CONVERSATIONS_DIRNAME
        conversation_id = wait_for_prompt(workspace, 0, marker)
        wait_for_progress(workspace, conversation_id)
        old_container = (workspace / "container.id").read_text().strip()

        run_cli(repo, "stop")

        def stopped() -> bool:
            registry.refresh()
            current = registry.get_by_id(sid)
            return current is not None and current.status is SessionStatus.STOPPED

        wait_until(stopped, "daemon-confirmed hard stop", timeout=60)
        assert runner_lock.runner_alive(workspace) is False
        assert not container_is_running(old_container)
        assert not tmux_session_exists(sanitize_tmux_name(sid))
        assert sid in control.read_control(repo).stopped_sessions

        reset, reset_fd = _reset_process(repo, "--session-id", sid)
        cleanup.callback(_close_interactive, reset, reset_fd)
        prompt = wait_for_process_output(
            reset, b"retire conversation epoch 0?", output_fd=reset_fd,
        )

        # Resume while the reset waits for confirmation; the daemon relaunches
        # a real runner that writes the current-epoch conversation.
        run_cli(repo, "resume")
        resumed_id = wait_for_prompt(workspace, 0, "NEW container with a FRESH clone")
        assert resumed_id == conversation_id
        new_container = (workspace / "container.id").read_text().strip()
        assert new_container != old_container and container_is_running(new_container)

        os.write(reset_fd, b"y\n")
        output = _drain(reset, reset_fd, prompt)
        assert reset.returncode != 0, output.decode(errors="replace")
        assert b"reset to epoch" not in output

        state = conversation_state.read_state(conv_root)
        assert conversation_state.current_epoch(state) == 0
        assert not state.get("resets")
        assert runner_lock.runner_alive(workspace) is True
        assert container_is_running(new_container)
        wait_for_progress(workspace, conversation_id)


@pytest.mark.docker
@pytest.mark.network
def test_corrupt_conversation_and_control_state_require_explicit_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    require_live_environment(("SCIENCEHANDS_LIVE_GH_REPO", "GH_TOKEN"), executables=("docker",))
    repo = os.environ["SCIENCEHANDS_LIVE_GH_REPO"]
    isolate_live_runtime(tmp_path, monkeypatch)
    registry = SessionRegistry()
    sid, conv_root, _ = _stopped_session(
        repo, tmp_path / "runs" / f"invalid-{uuid.uuid4().hex}", registry,
    )
    control.set_mode(repo, control.RunMode.PAUSED)

    state_path = conv_root / conversation_state.CONVERSATION_STATE_FILENAME
    corrupt_conversation = '{"epoch": -1}'
    state_path.write_text(corrupt_conversation)
    reset = run_cli_result(repo, "reset-conversation", "--session-id", sid, "--yes")
    assert reset.returncode != 0
    assert "reset to epoch" not in reset.stdout
    assert state_path.read_text() == corrupt_conversation
    assert control.read_control(repo).mode is control.RunMode.PAUSED

    control_path = control.control_path(repo)
    corrupt_control = '{"repo":'
    control_path.write_text(corrupt_control)
    resume = run_cli_result(repo, "resume")
    assert resume.returncode != 0
    assert control_path.read_text() == corrupt_control

    # A default start releases ordinary holds; it must not treat unreadable
    # control as "nothing held" and run.
    starter = LiveDaemon.launch_from_cli(tmp_path, repo, keep_hold=False)
    try:
        wait_until(lambda: starter.process.poll() is not None, "start refusal", timeout=120)
        assert starter.process.returncode != 0, starter.log()
        assert "daemon started" not in starter.log()
    finally:
        starter.stop()
    assert control_path.read_text() == corrupt_control
    registry.refresh()
    assert registry.get_by_id(sid).status is SessionStatus.STOPPED
