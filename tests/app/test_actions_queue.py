from pathlib import Path
import subprocess
from threading import Event, Thread
from types import SimpleNamespace

import pytest

from sciencehands.app import actions
from sciencehands.app.session_manager import SessionHeld


def _session_manager():
    return SimpleNamespace(
        registry=SimpleNamespace(get_by_id=lambda _session_id: None)
    )


def _queued_action(tmp_path: Path) -> actions.AgentAction:
    outbox = tmp_path / "outbox"
    outbox.mkdir()
    path = outbox / "action_1.json"
    path.write_text('{"action": "message_cosolver", "payload": {}}')
    return actions.AgentAction(
        action="message_cosolver", _outbox_path=path,
    )


def test_held_action_remains_queued_for_retry(tmp_path, monkeypatch):
    action = _queued_action(tmp_path)

    def held(*_args):
        raise SessionHeld("issue is paused")

    monkeypatch.setattr(actions, "_execute_message_cosolver", held)
    actions.execute_actions([action], _session_manager(), "runner.py", dry_run=False)

    assert action._outbox_path.is_file()
    assert not (action._outbox_path.parent / "errors").exists()


def test_permanent_action_failure_moves_out_of_the_live_queue(tmp_path, monkeypatch):
    action = _queued_action(tmp_path)

    def rejected(*_args):
        raise ValueError("invalid action payload")

    monkeypatch.setattr(actions, "_execute_message_cosolver", rejected)
    actions.execute_actions([action], _session_manager(), "runner.py", dry_run=False)

    assert not action._outbox_path.exists()
    assert (action._outbox_path.parent / "errors" / action._outbox_path.name).is_file()


@pytest.mark.parametrize("action_type", ["launch_cosolver", "message_cosolver"])
def test_terminal_coadvisor_action_is_not_archived_as_delivered(
    tmp_path, monkeypatch, action_type,
):
    from sciencehands.app.data_models import SessionStatus

    monkeypatch.setenv("SCIENCEHANDS_CONTROL_DIR", str(tmp_path / "control"))
    monkeypatch.setenv("SCIENCEHANDS_RUN_ROOT", str(tmp_path / "runs"))
    action = _queued_action(tmp_path)
    action.action = action_type
    action.session_id = "stopped-coadvisor"
    source = SimpleNamespace(
        repo="owner/repo",
        issue_number=None,
        session_id=action.session_id,
        status=SessionStatus.CRASHED,
    )
    manager = SimpleNamespace(
        registry=SimpleNamespace(
            get_by_id=lambda _sid: source,
            find_coadvisor=lambda _repo: None,
        )
    )

    actions.execute_actions([action], manager, "runner.py", dry_run=False)

    assert action._outbox_path.is_file()
    assert not (action._outbox_path.parent / "processed" / action._outbox_path.name).exists()


@pytest.mark.parametrize(
    "error",
    [
        subprocess.CalledProcessError(1, ["tmux", "new-session"]),
        subprocess.TimeoutExpired(["tmux", "new-session"], timeout=5),
    ],
)
def test_subprocess_launch_failure_keeps_action_queued_for_retry(
    tmp_path, monkeypatch, error,
):
    action = _queued_action(tmp_path)

    def failed_launch(*_args):
        raise error

    monkeypatch.setattr(actions, "_execute_message_cosolver", failed_launch)
    actions.execute_actions([action], _session_manager(), "runner.py", dry_run=False)

    assert action._outbox_path.is_file()
    assert not (action._outbox_path.parent / "errors" / action._outbox_path.name).exists()


def test_reset_generation_retires_an_action_scanned_before_reset(tmp_path, monkeypatch):
    from sciencehands.app import control

    monkeypatch.setenv(control.CONTROL_DIR_ENV, str(tmp_path / "control"))
    monkeypatch.setenv("SCIENCEHANDS_RUN_ROOT", str(tmp_path / "runs"))
    action = _queued_action(tmp_path)
    source = SimpleNamespace(repo="owner/repo", issue_number=None, session_id="session")
    manager = SimpleNamespace(
        registry=SimpleNamespace(get_by_id=lambda _session_id: source)
    )
    control.discard_resume_work("owner/repo", advance_generation=True)
    monkeypatch.setattr(
        actions, "_execute_message_cosolver",
        lambda *_args: (_ for _ in ()).throw(AssertionError("stale action executed")),
    )

    actions.execute_actions(
        [action], manager, "runner.py", dry_run=False, work_generation=0
    )

    assert not action._outbox_path.exists()
    assert action._outbox_path.with_name(
        f"{action._outbox_path.name}.retired-1"
    ).is_file()


def test_reset_waits_for_inflight_action_before_advancing_generation(tmp_path, monkeypatch):
    from sciencehands.app import control

    repo = "owner/repo"
    monkeypatch.setenv(control.CONTROL_DIR_ENV, str(tmp_path / "control"))
    action = _queued_action(tmp_path)
    action._repo = repo
    source = SimpleNamespace(repo=repo, issue_number=None, session_id="session")
    manager = SimpleNamespace(
        registry=SimpleNamespace(get_by_id=lambda _session_id: source)
    )
    action_entered = Event()
    release_action = Event()
    reset_started = Event()
    reset_done = Event()
    events = []

    def execute(_action, _manager):
        events.append("action-start")
        action_entered.set()
        assert release_action.wait(timeout=5)
        events.append("action-end")

    def reset():
        reset_started.set()
        with control.lifecycle_lock(repo):
            control.discard_resume_work(repo, advance_generation=True)
            events.append("reset")
            reset_done.set()

    monkeypatch.setattr(actions, "_execute_message_cosolver", execute)
    monkeypatch.setattr(actions, "record_for_transcript", lambda *_args, **_kwargs: None)
    worker = Thread(
        target=actions.execute_actions,
        args=([action], manager, "runner.py", False),
        kwargs={"work_generation": 0},
    )
    resetter = Thread(target=reset)
    worker.start()
    try:
        assert action_entered.wait(timeout=5)
        resetter.start()
        assert reset_started.wait(timeout=5)
        assert not reset_done.wait(timeout=0.1)
    finally:
        release_action.set()
        worker.join(timeout=5)
        if resetter.ident is not None:
            resetter.join(timeout=5)

    assert not worker.is_alive()
    assert not resetter.is_alive()
    assert events == ["action-start", "action-end", "reset"]
    assert control.read_control(repo).work_generation == 1
