import json
import threading
import uuid
from unittest.mock import MagicMock

import pytest

from sciencehands.app import conversation_state
from sciencehands.app.base_runner import _ConversationRunner, _TurnObservation
from sciencehands.app.conversation_health import (
    ConversationHealth, active_conversation_dir, read_health, record_outcome,
)
from sciencehands.app.data_models import Trigger


def event(conv, index, **payload):
    directory = conv / "events"
    directory.mkdir(parents=True, exist_ok=True)
    payload.setdefault("id", str(index))
    (directory / f"event-{index:05d}-id.json").write_text(json.dumps(payload))


def user(conv, index):
    event(conv, index, kind="MessageEvent", source="user")


def status(conv, index, value):
    event(conv, index, kind="ConversationStateUpdateEvent", key="execution_status", value=value)


def trigger(key="mention"):
    return Trigger(
        "mention_comment", "https://github.com/acme/lab/issues/1", "request",
        "@sciencehands hello", "human", key, "acme/lab", 1,
    )


def test_actual_error_event_is_not_runner_idle(tmp_path):
    status(tmp_path, 247, "error")
    (tmp_path / "status.json").write_text('{"status":"idle","detail":"agent turn complete"}')
    assert read_health(tmp_path).execution_status == "error"


def test_sequence_order_not_mtime(tmp_path):
    status(tmp_path, 10, "error")
    status(tmp_path, 2, "running")
    assert read_health(tmp_path).execution_status == "error"


def test_unknown_missing_or_malformed_event_is_not_success(tmp_path, caplog):
    event(tmp_path, 0, kind="MessageEvent", source="user")
    (tmp_path / "events" / "event-00001-bad.json").write_text("{")
    assert read_health(tmp_path).label == "unknown (no observed progress)"
    assert "Cannot read conversation event" in caplog.text


def test_fallback_error_superseded_only_by_new_execution_event(tmp_path):
    status(tmp_path, 0, "finished")
    record_outcome(tmp_path, ConversationHealth("error", "connection refused", "0"))
    assert read_health(tmp_path).detail == "connection refused"
    status(tmp_path, 1, "running")
    assert read_health(tmp_path).execution_status == "running"
    assert read_health(tmp_path).detail == ""


def test_explicit_error_cannot_be_masked_by_no_outcome(tmp_path):
    status(tmp_path, 0, "error")
    record_outcome(tmp_path, ConversationHealth("unknown", event_id="0"))
    assert read_health(tmp_path).execution_status == "error"


def test_new_epoch_does_not_inherit_archived_error(tmp_path):
    root = tmp_path / "agent_conversations"
    root.mkdir()
    old = root / uuid.uuid5(uuid.NAMESPACE_URL, conversation_state.conversation_key(tmp_path.name, 0)).hex
    status(old, 0, "error")
    conversation_state.record_reset(root)
    assert active_conversation_dir(tmp_path) is None
    new = root / uuid.uuid5(uuid.NAMESPACE_URL, conversation_state.conversation_key(tmp_path.name, 1)).hex
    new.mkdir()
    assert active_conversation_dir(tmp_path) == new
    assert read_health(new).execution_status == "unknown"
    assert read_health(old).execution_status == "error"


@pytest.mark.parametrize("error", [RuntimeError("LLM unavailable"), RuntimeError("Remote conversation got stuck")])
def test_error_persists_after_repeated_polling_and_exception_consumption(tmp_path, error):
    observation = _TurnObservation(tmp_path, tmp_path / "conversation", "coadvisor")
    observation.begin(trigger())
    conv = MagicMock()
    conv.run.side_effect = error
    runner = _ConversationRunner(conv, "coadvisor", on_complete=observation.finish)
    runner.ensure_running()
    runner._thread.join()
    writes = []
    with pytest.raises(RuntimeError):
        runner.check_exception()
    for _ in range(3):
        runner.check_exception()
        assert not runner.record_completion(
            lambda state, detail: writes.append((state, detail)), observation.completion_detail
        )
    assert all(state == "idle" and "error:" in detail for state, detail in writes)
    assert "agent turn complete" not in repr(writes)
    assert read_health(observation.conv_dir).execution_status in {"error", "stuck"}


def test_successful_turn_records_idle_completion(tmp_path):
    conv_dir = tmp_path / "conversation"
    observation = _TurnObservation(tmp_path, conv_dir, "coadvisor")
    observation.begin(trigger())
    user(conv_dir, 0)
    conv = MagicMock()

    def run(**kwargs):
        status(conv_dir, 1, "running")
        event(conv_dir, 2, kind="ActionEvent", source="agent")
        status(conv_dir, 3, "finished")

    conv.run.side_effect = run
    runner = _ConversationRunner(conv, "coadvisor", on_complete=observation.finish)
    runner.ensure_running()
    runner.join()
    write = MagicMock()
    assert runner.record_completion(write, observation.completion_detail) is False
    write.assert_called_once_with("idle", "agent turn complete")
    assert read_health(conv_dir).execution_status == "finished"


def test_zero_step_return_preserves_explicit_error_and_marks_trigger_ready(tmp_path):
    conv_dir = tmp_path / "conversation"
    status(conv_dir, 0, "error")
    observation = _TurnObservation(tmp_path, conv_dir, "coadvisor")
    observation.begin(trigger())
    user(conv_dir, 1)
    observation.finish(None)
    assert read_health(conv_dir).execution_status == "error"
    record = json.loads(observation.recovery_path.read_text())
    assert record["state"] == "ready"
    assert record["execution_status"] == "error"
    assert record["progress"] is False


def test_new_conversation_zero_steps_never_clears_previous_failure(tmp_path):
    old, new = tmp_path / "old", tmp_path / "new"
    status(old, 0, "error")
    observation = _TurnObservation(tmp_path, new, "coadvisor")
    observation.begin(trigger())
    user(new, 0)
    status(new, 1, "finished")
    observation.finish(None)
    assert read_health(new).label == "finished (no observed progress)"
    assert read_health(old).execution_status == "error"
    assert observation.completion_detail != "agent turn complete"


def test_previous_progress_not_reused_for_new_no_outcome_turn(tmp_path):
    conv_dir = tmp_path / "conversation"
    user(conv_dir, 0)
    event(conv_dir, 1, kind="ActionEvent", source="agent")
    status(conv_dir, 2, "finished")
    observation = _TurnObservation(tmp_path, conv_dir, "coadvisor")
    observation.begin(trigger())
    user(conv_dir, 3)
    observation.finish(None)
    assert read_health(conv_dir).label == "unknown (no observed progress)"


def test_non_coadvisor_turn_does_not_create_github_recovery_notification(tmp_path):
    observation = _TurnObservation(tmp_path, tmp_path / "conversation", "cosolver")
    observation.begin(trigger())
    observation.finish(RuntimeError("failed"))
    assert observation.recovery_path is None


def test_return_without_terminal_event_is_unknown_not_running(tmp_path):
    conv_dir = tmp_path / "conversation"
    observation = _TurnObservation(tmp_path, conv_dir, "coadvisor")
    observation.begin(trigger())
    user(conv_dir, 0)
    status(conv_dir, 1, "running")
    observation.finish(None)
    assert read_health(conv_dir).execution_status == "unknown"
    record = json.loads(observation.recovery_path.read_text())
    assert record["execution_status"] == "unknown"
    assert record["progress"] is False


def test_no_persistence_means_unknown_progress_not_zero_progress(tmp_path):
    observation = _TurnObservation(tmp_path, None, "coadvisor")
    observation.begin(trigger())
    observation.finish(None)
    record = json.loads(observation.recovery_path.read_text())
    assert record["execution_status"] == "unknown"
    assert record["progress"] is None


def test_text_reply_without_actions_is_observed_progress(tmp_path):
    conv_dir = tmp_path / "conversation"
    observation = _TurnObservation(tmp_path, conv_dir, "coadvisor")
    observation.begin(trigger())
    user(conv_dir, 0)
    event(conv_dir, 1, kind="MessageEvent", source="agent",
          llm_message={"content": [{"type": "text", "text": "No action needed."}]})
    status(conv_dir, 2, "finished")
    observation.finish(None)
    assert observation.completion_detail == "agent turn complete"
    assert read_health(conv_dir).agent_responses == 1


def test_completion_waits_for_terminal_status_to_flush_to_host(tmp_path):
    conv_dir = tmp_path / "conversation"
    observation = _TurnObservation(tmp_path, conv_dir, "coadvisor")
    observation.begin(trigger())
    user(conv_dir, 0)
    status(conv_dir, 1, "running")
    event(conv_dir, 2, kind="ActionEvent", source="agent")
    flush = threading.Timer(0.1, lambda: status(conv_dir, 3, "finished"))
    flush.start()
    try:
        observation.finish(None)
    finally:
        flush.join()
    assert observation.completion_detail == "agent turn complete"
    assert read_health(conv_dir).execution_status == "finished"
