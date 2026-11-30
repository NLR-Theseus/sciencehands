"""Tests for _ConversationRunner thread lifecycle management.

These tests verify the non-breaking contract of the async conversation-thread
model introduced in base_runner.py:

  - New messages injected via send_message() while a run() thread is alive
    are picked up without restarting the thread.
  - When the thread exits naturally a new one is started on the next
    ensure_running() call so the queued message is processed.
  - Exceptions from the background thread are surfaced synchronously.
"""

from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager
from unittest.mock import MagicMock

import pytest

from sciencehands.app.base_runner import (
    _ConversationRunner,
    _apply_ephemeral_run_control,
    _notify_coadvisor_of_conversation_error,
)
from sciencehands.app import control
from sciencehands.app.data_models import Trigger


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _blocking_conv(event: threading.Event) -> MagicMock:
    """Conversation whose run() blocks until `event` is set."""
    conv = MagicMock()
    # base_runner calls run(timeout=...), as RemoteConversation.run accepts.
    conv.run.side_effect = lambda *_args, **_kwargs: event.wait()
    return conv


def _instant_conv() -> MagicMock:
    """Conversation whose run() returns immediately."""
    return MagicMock()


def _raising_conv(exc: BaseException) -> MagicMock:
    """Conversation whose run() raises `exc`."""
    conv = MagicMock()
    conv.run.side_effect = exc
    return conv


class TestConversationErrorNotification:
    def test_writes_durable_message_coadvisor_action(self, tmp_path):
        outbox = tmp_path / "outbox"
        error = RuntimeError("Remote conversation got stuck")

        action_path = _notify_coadvisor_of_conversation_error(
            outbox=outbox,
            agent_name="cosolver",
            identity="DataAnalysisAgent",
            repo="acme/lab",
            issue_number=42,
            conversation_id="conversation-123",
            error=error,
            traceback_text="Traceback:\nRuntimeError: Remote conversation got stuck",
        )

        assert action_path is not None
        payload = json.loads(action_path.read_text())
        assert payload["action"] == "message_coadvisor"
        message = payload["payload"]["message"]
        assert "terminated without completing" in message
        assert "runner remains alive" in message
        assert "cosolver" in message
        assert "DataAnalysisAgent" in message
        assert "acme/lab" in message
        assert "Issue: #42" in message
        assert "conversation-123" in message
        assert "RuntimeError: Remote conversation got stuck" in message
        assert "Traceback:" in message
        assert list(outbox.glob("*.tmp")) == []

    @pytest.mark.parametrize("agent_name", ["coadvisor", "swe-agent"])
    def test_skips_roles_without_live_runner(self, tmp_path, agent_name):
        action_path = _notify_coadvisor_of_conversation_error(
            outbox=tmp_path / "outbox",
            agent_name=agent_name,
            identity=None,
            repo="acme/lab",
            issue_number=None,
            conversation_id="conversation-123",
            error=RuntimeError("boom"),
            traceback_text="traceback",
        )

        assert action_path is None
        assert not (tmp_path / "outbox").exists()

    def test_write_failure_is_nonfatal(self, tmp_path, capsys):
        outbox = tmp_path / "not-a-directory"
        outbox.write_text("occupied")

        action_path = _notify_coadvisor_of_conversation_error(
            outbox=outbox,
            agent_name="cosolver",
            identity=None,
            repo="acme/lab",
            issue_number=42,
            conversation_id="conversation-123",
            error=RuntimeError("boom"),
            traceback_text="traceback",
        )

        assert action_path is None
        assert "failed to notify coadvisor" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# ensure_running
# ---------------------------------------------------------------------------

class TestPauseResume:
    def test_pause_is_nonblocking_and_resume_restarts_the_remote_run(self):
        run_started = threading.Event()
        finish_run = threading.Event()
        pause_started = threading.Event()
        finish_pause = threading.Event()
        conv = MagicMock()

        def run(*, blocking=True, **kwargs):
            if blocking:
                run_started.set()
                assert finish_run.wait(5)

        def pause():
            pause_started.set()
            assert finish_pause.wait(5)

        conv.run.side_effect = run
        conv.pause.side_effect = pause
        runner = _ConversationRunner(conv, "agent")
        runner.ensure_running()
        assert run_started.wait(5)
        try:
            runner.request_pause()
            assert pause_started.wait(5)
            assert runner.pause_pending
            with pytest.raises(RuntimeError, match="pending pause"):
                runner.resume()
            finish_pause.set()
            runner._pause_thread.join(5)
            assert not runner.pause_pending
            assert runner.is_alive
            runner.resume()
            conv.run.assert_called_with(blocking=False)
            assert conv.run.call_count == 2
        finally:
            finish_pause.set()
            finish_run.set()
            runner.join()

    def test_pause_errors_are_surfaced(self):
        conv = MagicMock()
        conv.pause.side_effect = RuntimeError("pause RPC failed")
        runner = _ConversationRunner(conv, "agent")
        runner.request_pause()
        runner._pause_thread.join(5)
        for _ in range(2):
            with pytest.raises(RuntimeError, match="pause RPC failed"):
                runner.check_exception()
            assert runner.pause_pending

    def test_resume_starts_a_waiter_if_the_previous_run_finished(self):
        conv = _instant_conv()
        runner = _ConversationRunner(conv, "agent")
        runner.ensure_running()
        runner.join()
        runner.resume()
        runner.join()
        assert conv.run.call_count == 2
        assert "blocking" not in conv.run.call_args.kwargs

    def test_one_shot_resume_restarts_remote_run_when_waiter_survives_pause(self):
        finish_run = threading.Event()
        pause_started = threading.Event()
        finish_pause = threading.Event()
        conv = MagicMock()

        def run(*, blocking=True, **_kwargs):
            if blocking:
                finish_run.wait(5)

        conv.run.side_effect = run
        conv.pause.side_effect = lambda: (
            pause_started.set(),
            finish_pause.wait(5),
        )
        runner = _ConversationRunner(conv, "swe-agent")
        statuses = []
        write_status = lambda status, _detail: statuses.append(status)
        runner.ensure_running("initial")
        try:
            for _ in range(100):
                if conv.run.call_count:
                    break
                time.sleep(0.01)
            held = _apply_ephemeral_run_control(
                control.RunMode.PAUSED, False, runner, write_status
            )
            assert held
            assert pause_started.wait(5)
            assert statuses == ["pausing"]
            finish_pause.set()
            runner._pause_thread.join(5)
            held = _apply_ephemeral_run_control(
                control.RunMode.PAUSED, held, runner, write_status
            )
            assert held
            assert statuses[-1] == "paused"
            held = _apply_ephemeral_run_control(
                control.RunMode.RUNNING, held, runner, write_status
            )
            assert not held
            assert conv.run.call_count == 2
            assert conv.run.call_args.kwargs == {"blocking": False}
        finally:
            finish_pause.set()
            finish_run.set()
            runner.join()


class TestEnsureRunning:
    def test_infinite_timeout_uses_valid_json(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SCIENCEHANDS_RUN_TIMEOUT_SECONDS", "inf")
        monkeypatch.setenv("SCIENCEHANDS_RUNTIME_STATUS", "true")
        conv = _instant_conv()
        conv.id = "conversation-123"
        path = tmp_path / "run.json"
        runner = _ConversationRunner(conv, "agent", runtime_budget_path=path)
        runner.ensure_running()
        runner.join()
        assert json.loads(path.read_text()) == {
            "conversation_id": "conversation-123", "deadline_unix": None,
        }
        assert "Infinity" not in path.read_text()
        conv.run.assert_called_once_with(timeout=float("inf"))

    def test_runtime_deadline_is_written_once_per_run(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SCIENCEHANDS_RUNTIME_STATUS", "true")
        monkeypatch.setenv("SCIENCEHANDS_RUN_TIMEOUT_SECONDS", "120")
        event = threading.Event()
        conv = _blocking_conv(event)
        conv.id = "conversation-123"
        path = tmp_path / "run.json"
        runner = _ConversationRunner(conv, "agent", runtime_budget_path=path)
        before = time.time()
        runner.ensure_running("first")
        try:
            for _ in range(100):
                if conv.run.call_count:
                    break
                time.sleep(0.01)
            snapshot = json.loads(path.read_text())
            assert snapshot["conversation_id"] == "conversation-123"
            assert before + 120 <= snapshot["deadline_unix"] <= time.time() + 120
            runner.ensure_running("message")
            assert json.loads(path.read_text()) == snapshot
        finally:
            event.set()
            runner.join()
        conv.run.side_effect = None
        runner.ensure_running("second")
        runner.join()
        assert json.loads(path.read_text())["deadline_unix"] > snapshot["deadline_unix"]
        assert not path.with_suffix(".tmp").exists()
        assert path.stat().st_mode & 0o777 == 0o644
        conv.run.assert_called_with(timeout=120)

    def test_runtime_budget_write_failure_is_surfaced(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SCIENCEHANDS_RUNTIME_STATUS", "true")
        conv = _instant_conv()
        runner = _ConversationRunner(
            conv, "agent", runtime_budget_path=tmp_path / "missing" / "run.json"
        )
        runner.ensure_running()
        with pytest.raises(OSError):
            runner.join()
        conv.run.assert_not_called()

    @pytest.mark.parametrize("timeout", ["0", "-0.0", "-1", "nan", "-inf", "infinite", "bad"])
    @pytest.mark.parametrize("telemetry", ["true", "false"])
    def test_invalid_timeout_is_surfaced(self, tmp_path, monkeypatch, timeout, telemetry):
        monkeypatch.setenv("SCIENCEHANDS_RUN_TIMEOUT_SECONDS", timeout)
        monkeypatch.setenv("SCIENCEHANDS_RUNTIME_STATUS", telemetry)
        conv = _instant_conv()
        conv.id = "conversation-123"
        path = tmp_path / "run.json"
        runner = _ConversationRunner(conv, "agent", runtime_budget_path=path)
        runner.ensure_running()
        with pytest.raises(ValueError, match="SCIENCEHANDS_RUN_TIMEOUT_SECONDS.*> 0"):
            runner.join()
        conv.run.assert_not_called()
        assert not path.exists()
        assert not path.with_suffix(".tmp").exists()

    @pytest.mark.parametrize("timeout", ["0.5", "120", "inf"])
    @pytest.mark.parametrize("telemetry", ["true", "false"])
    def test_valid_timeout_is_forwarded(self, monkeypatch, timeout, telemetry):
        monkeypatch.setenv("SCIENCEHANDS_RUN_TIMEOUT_SECONDS", timeout)
        monkeypatch.setenv("SCIENCEHANDS_RUNTIME_STATUS", telemetry)
        conv = _instant_conv()
        runner = _ConversationRunner(conv, "agent")
        runner.ensure_running()
        runner.join()
        conv.run.assert_called_once_with(timeout=float(timeout))

    def test_starts_thread_when_none_exists(self):
        conv = _instant_conv()
        runner = _ConversationRunner(conv, "agent")
        assert not runner.is_alive
        runner.ensure_running("label")
        runner.join()
        conv.run.assert_called_once()

    def test_noop_when_thread_is_alive(self):
        ev = threading.Event()
        conv = _blocking_conv(ev)
        runner = _ConversationRunner(conv, "agent")
        runner.ensure_running("first")
        time.sleep(0.05)  # thread is running
        assert runner.is_alive
        runner.ensure_running("second")  # should not start a new thread
        assert conv.run.call_count == 1
        ev.set()

    def test_starts_new_thread_after_previous_exited_cleanly(self):
        conv = _instant_conv()
        runner = _ConversationRunner(conv, "agent")
        runner.ensure_running("first")
        runner.join()
        assert not runner.is_alive
        runner.ensure_running("second")
        runner.join()
        assert conv.run.call_count == 2

    def test_message_during_on_complete_starts_new_thread(self):
        """A message sent after run() returns, while on_complete is still
        running, must start a new run() rather than be treated as injected."""
        in_complete = threading.Event()
        release = threading.Event()

        def _on_complete(_error):
            in_complete.set()
            release.wait(5)

        conv = _instant_conv()
        runner = _ConversationRunner(conv, "agent", on_complete=_on_complete)
        runner.ensure_running("first")
        assert in_complete.wait(5)

        threading.Timer(0.1, release.set).start()
        assert not runner.is_alive  # waits for on_complete to finish
        runner.ensure_running("second")
        runner.join()
        assert conv.run.call_count == 2

    def test_on_complete_can_check_is_alive_without_deadlock(self):
        seen: list[bool] = []
        runner: _ConversationRunner

        def _on_complete(_error):
            seen.append(runner.is_alive)

        runner = _ConversationRunner(_instant_conv(), "agent", on_complete=_on_complete)
        runner.ensure_running("first")
        runner.join()
        assert seen == [True]

    def test_reraises_exception_from_dead_thread(self):
        conv = _raising_conv(RuntimeError("boom"))
        runner = _ConversationRunner(conv, "agent")
        runner.ensure_running("first")
        runner._thread.join()  # wait without surfacing exception
        with pytest.raises(RuntimeError, match="boom"):
            runner.ensure_running("second")

    def test_notifies_when_ensure_running_surfaces_exception(self):
        notifications: list[tuple[BaseException, str]] = []
        conv = _raising_conv(RuntimeError("boom"))
        runner = _ConversationRunner(
            conv,
            "agent",
            on_error=lambda error, traceback_text: notifications.append(
                (error, traceback_text)
            ),
        )
        runner.ensure_running("first")
        runner._thread.join()

        with pytest.raises(RuntimeError, match="boom"):
            runner.ensure_running("second")

        assert len(notifications) == 1
        assert notifications[0][0] is conv.run.side_effect
        assert "RuntimeError: boom" in notifications[0][1]

    def test_retries_notification_callback_after_transient_failure(self):
        attempts = 0

        def _notify(_error: BaseException, _traceback_text: str) -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OSError("disk temporarily unavailable")

        conv = _raising_conv(RuntimeError("boom"))
        runner = _ConversationRunner(conv, "agent", on_error=_notify)
        runner.ensure_running("first")
        runner._thread.join()

        with pytest.raises(RuntimeError, match="boom"):
            runner.check_exception()
        with pytest.raises(RuntimeError, match="boom"):
            runner.check_exception()

        assert attempts == 2
        runner.check_exception()

    def test_does_not_notify_for_nonrecoverable_base_exception(self):
        notifications: list[BaseException] = []
        conv = _raising_conv(SystemExit("stop"))
        runner = _ConversationRunner(
            conv,
            "agent",
            on_error=lambda error, _traceback_text: notifications.append(error),
        )
        runner.ensure_running("first")
        runner._thread.join()

        with pytest.raises(SystemExit, match="stop"):
            runner.check_exception()

        assert notifications == []

    def test_clears_exception_holder_after_reraise(self):
        conv = _raising_conv(RuntimeError("boom"))
        runner = _ConversationRunner(conv, "agent")
        runner.ensure_running("first")
        runner._thread.join()
        with pytest.raises(RuntimeError):
            runner.ensure_running("second")
        # exc_holder is now clear; subsequent call should not raise
        conv.run.side_effect = None
        runner.ensure_running("third")  # must not raise
        runner.join()

    def test_thread_name_includes_label(self):
        conv = _instant_conv()
        runner = _ConversationRunner(conv, "agent")
        runner.ensure_running("my-label")
        assert runner._thread is not None
        assert "my-label" in runner._thread.name
        runner.join()

    def test_thread_name_default_when_no_label(self):
        conv = _instant_conv()
        runner = _ConversationRunner(conv, "agent")
        runner.ensure_running()
        assert runner._thread is not None
        assert runner._thread.name == "conv-run"
        runner.join()


# ---------------------------------------------------------------------------
# check_exception
# ---------------------------------------------------------------------------


class TestCheckException:
    def test_raises_if_thread_died_with_exception(self):
        conv = _raising_conv(ValueError("oops"))
        runner = _ConversationRunner(conv, "agent")
        runner.ensure_running("x")
        runner._thread.join()
        with pytest.raises(ValueError, match="oops"):
            runner.check_exception()

    def test_noop_if_thread_died_cleanly(self):
        conv = _instant_conv()
        runner = _ConversationRunner(conv, "agent")
        runner.ensure_running("x")
        runner._thread.join()
        runner.check_exception()  # must not raise

    def test_noop_if_thread_is_alive(self):
        ev = threading.Event()
        conv = _blocking_conv(ev)
        runner = _ConversationRunner(conv, "agent")
        runner.ensure_running("x")
        time.sleep(0.05)
        runner.check_exception()  # must not raise
        ev.set()

    def test_clears_holder_after_raise(self):
        conv = _raising_conv(ValueError("oops"))
        runner = _ConversationRunner(conv, "agent")
        runner.ensure_running("x")
        runner._thread.join()
        with pytest.raises(ValueError):
            runner.check_exception()
        runner.check_exception()  # second call must not raise


# ---------------------------------------------------------------------------
# is_alive
# ---------------------------------------------------------------------------


class TestIsAlive:
    def test_false_before_any_thread(self):
        runner = _ConversationRunner(MagicMock(), "agent")
        assert not runner.is_alive

    def test_true_while_thread_is_running(self):
        ev = threading.Event()
        conv = _blocking_conv(ev)
        runner = _ConversationRunner(conv, "agent")
        runner.ensure_running("x")
        time.sleep(0.05)
        assert runner.is_alive
        ev.set()

    def test_false_after_thread_exits(self):
        conv = _instant_conv()
        runner = _ConversationRunner(conv, "agent")
        runner.ensure_running("x")
        runner._thread.join()
        assert not runner.is_alive


# ---------------------------------------------------------------------------
# join
# ---------------------------------------------------------------------------


class TestJoin:
    def test_noop_when_no_thread(self):
        runner = _ConversationRunner(MagicMock(), "agent")
        runner.join()  # must not raise

    def test_waits_for_thread_to_complete(self):
        completed: list[bool] = []
        conv = MagicMock()

        def _slow_run(*_args, **_kwargs) -> None:
            time.sleep(0.1)
            completed.append(True)

        conv.run.side_effect = _slow_run
        runner = _ConversationRunner(conv, "agent")
        runner.ensure_running("x")
        runner.join()
        assert completed == [True]

    def test_reraises_exception_on_join(self):
        conv = _raising_conv(RuntimeError("fail"))
        runner = _ConversationRunner(conv, "agent")
        runner.ensure_running("x")
        with pytest.raises(RuntimeError, match="fail"):
            runner.join()

    def test_join_on_already_finished_thread_is_safe(self):
        conv = _instant_conv()
        runner = _ConversationRunner(conv, "agent")
        runner.ensure_running("x")
        runner._thread.join()  # wait externally
        runner.join()  # second join must not raise


# ---------------------------------------------------------------------------
# Injection-while-running scenario
# ---------------------------------------------------------------------------


class TestMessageInjectionWhileRunning:
    """Verify the primary use-case: messages queued while run() is active."""

    def test_second_ensure_running_does_not_create_second_thread(self):
        """Simulate two triggers arriving while the first is being processed."""
        ev = threading.Event()
        conv = _blocking_conv(ev)
        runner = _ConversationRunner(conv, "agent")

        runner.ensure_running("trigger-1")
        time.sleep(0.05)
        first_thread = runner._thread

        # Second trigger arrives while the thread is still alive.
        runner.ensure_running("trigger-2")
        assert runner._thread is first_thread  # same thread object
        assert conv.run.call_count == 1

        ev.set()

    def test_new_thread_started_after_run_completes(self):
        """After the agent finishes, a subsequent trigger starts a new thread."""
        conv = _instant_conv()
        runner = _ConversationRunner(conv, "agent")

        runner.ensure_running("trigger-1")
        runner.join()
        first_thread = runner._thread

        runner.ensure_running("trigger-2")
        runner.join()
        assert runner._thread is not first_thread  # new thread
        assert conv.run.call_count == 2


def test_pause_at_delivery_ownership_does_not_deduplicate_undelivered_work(tmp_path, monkeypatch):
    monkeypatch.setenv("SCIENCEHANDS_RUN_ROOT", str(tmp_path / "runs"))
    monkeypatch.setenv("SCIENCEHANDS_CONTROL_DIR", str(tmp_path / "control"))
    repo = "o/r"
    trigger = Trigger(kind="issue_comment", repo=repo, key="accepted-work", number=12,
                      url="", title="request", body="followup", actor="operator")
    conversation = _instant_conv()
    runner = _ConversationRunner(conversation, "coadvisor")
    seen = set()
    original_lock = control.lifecycle_lock
    @contextmanager
    def pause_on_acquisition(repo):
        with original_lock(repo):
            control.set_mode(repo, control.RunMode.PAUSED)
            yield
    monkeypatch.setattr(control, "lifecycle_lock", pause_on_acquisition)
    assert runner.deliver_trigger(repo, None, trigger, "followup", seen) is False
    assert trigger.key not in seen
    conversation.send_message.assert_not_called()
    monkeypatch.setattr(control, "lifecycle_lock", original_lock)
    control.set_mode(repo, control.RunMode.RUNNING)
    conversation.send_message.side_effect = RuntimeError("handoff failed")
    with pytest.raises(RuntimeError, match="handoff failed"):
        runner.deliver_trigger(repo, None, trigger, "followup", seen)
    assert trigger.key not in seen
    conversation.send_message.side_effect = None
    assert runner.deliver_trigger(repo, None, trigger, "followup", seen) is True
    runner.join()
    assert trigger.key in seen
    assert conversation.send_message.call_count == 2
    conversation.send_message.assert_called_with("followup")


# ---------------------------------------------------------------------------
# Coadvisor: join-before-send vs injection-while-alive for other roles
# ---------------------------------------------------------------------------


def _simulate_inbox_trigger(conv_runner: "_ConversationRunner", agent_name: str) -> list[str]:
    """Simulate the inbox-trigger dispatch code from run_agent_session.

    Returns a log of events in the order they happened so tests can assert
    on sequencing without touching the full run_agent_session stack.
    """
    events: list[str] = []

    if agent_name == "coadvisor" and conv_runner.is_alive:
        events.append("join_called")
        conv_runner.join()
    conv_runner._conversation.send_message("followup-message")
    events.append("send_message_called")
    conv_runner.ensure_running("followup")
    return events


class TestCoadvisorBlocksOnJoinBeforeInject:
    """Coadvisor must finish its current turn before the next message is sent."""

    def test_join_called_before_send_when_thread_is_alive(self):
        """The join step appears in the event log before send_message_called."""
        ev = threading.Event()
        conv = _blocking_conv(ev)
        runner = _ConversationRunner(conv, "coadvisor")
        runner.ensure_running("initial")
        time.sleep(0.05)
        assert runner.is_alive

        # Unblock after a short delay so join() returns in finite time.
        def _unblock() -> None:
            time.sleep(0.05)
            ev.set()

        threading.Thread(target=_unblock, daemon=True).start()

        events = _simulate_inbox_trigger(runner, "coadvisor")

        assert events == ["join_called", "send_message_called"]

    def test_thread_is_dead_when_send_message_is_called(self):
        """After the join, the previous run() thread must have exited."""
        ev = threading.Event()
        conv = _blocking_conv(ev)
        runner = _ConversationRunner(conv, "coadvisor")
        runner.ensure_running("initial")
        time.sleep(0.05)

        def _unblock() -> None:
            time.sleep(0.05)
            ev.set()

        threading.Thread(target=_unblock, daemon=True).start()

        thread_alive_at_send: list[bool] = []
        original_send = conv.send_message

        def _patched_send(*args, **kwargs):
            thread_alive_at_send.append(runner.is_alive)
            return original_send(*args, **kwargs) if callable(original_send) else None

        conv.send_message = _patched_send

        _simulate_inbox_trigger(runner, "coadvisor")

        # send_message was recorded
        assert thread_alive_at_send == [False]

    def test_no_join_when_thread_already_dead(self):
        """If the coadvisor thread has already finished, skip the join step."""
        conv = _instant_conv()
        runner = _ConversationRunner(conv, "coadvisor")
        runner.ensure_running("initial")
        runner.join()
        assert not runner.is_alive

        events = _simulate_inbox_trigger(runner, "coadvisor")

        assert "join_called" not in events
        assert "send_message_called" in events


class TestOtherRolesInjectWhileAlive:
    """cosolver and generic agents must NOT block on join — they inject mid-turn."""

    @pytest.mark.parametrize("role", ["cosolver", "default"])
    def test_no_join_while_thread_alive(self, role: str):
        ev = threading.Event()
        conv = _blocking_conv(ev)
        runner = _ConversationRunner(conv, role)
        runner.ensure_running("initial")
        time.sleep(0.05)
        assert runner.is_alive

        events = _simulate_inbox_trigger(runner, role)

        # join must NOT have been called — message was injected into running turn
        assert "join_called" not in events
        assert "send_message_called" in events
        assert runner.is_alive  # thread still running after injection

        ev.set()

    @pytest.mark.parametrize("role", ["cosolver", "default"])
    def test_thread_still_alive_when_send_called(self, role: str):
        """For non-coadvisor roles, send_message is called while run() is active."""
        ev = threading.Event()
        conv = _blocking_conv(ev)
        runner = _ConversationRunner(conv, role)
        runner.ensure_running("initial")
        time.sleep(0.05)

        thread_alive_at_send: list[bool] = []

        def _patched_send(*args, **kwargs):
            thread_alive_at_send.append(runner.is_alive)

        conv.send_message = _patched_send

        _simulate_inbox_trigger(runner, role)

        assert thread_alive_at_send == [True]

        ev.set()
