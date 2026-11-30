import importlib
import json
from pathlib import Path

import pytest

from sciencehands.openhands_patches import apply_llm_registry_telemetry_callbacks
from sciencehands.viewer.event_reader import load_llm_inputs, load_turns
from sciencehands.viewer.redact import redact_obj


def _write_event(conv: Path, index: int, payload: dict) -> None:
    events = conv / "events"
    events.mkdir(parents=True, exist_ok=True)
    (events / f"event-{index:05d}-test.json").write_text(json.dumps(payload))


def _log_event(log_id: str = "log-1", response_id: str = "resp-1") -> dict:
    return {
        "kind": "LLMCompletionLogEvent",
        "id": log_id,
        "model_name": "test-model",
        "usage_id": "agent",
        "log_data": json.dumps({
            "messages": [
                {"role": "system", "content": "system instructions"},
                {"role": "user", "content": "earlier trigger"},
                {"role": "assistant", "tool_calls": [{"id": "call-1"}]},
                {"role": "tool", "tool_call_id": "call-1", "content": "full tool result"},
                {"role": "user", "content": "current trigger"},
            ],
            "tools": [{"name": "shell", "parameters": {"type": "object"}}],
            "kwargs": {"temperature": 0.2, "max_tokens": 4096, "api_key": "opaque-key"},
            "response": {"id": response_id},
        }),
    }


def test_load_inputs_preserves_full_history_tools_and_settings(tmp_path: Path):
    event = _log_event()
    _write_event(tmp_path, 0, event)
    inputs = load_llm_inputs(tmp_path, response_id="resp-1")
    assert inputs["model"] == "test-model"
    assert inputs["usage_id"] == "agent"
    expected = json.loads(event["log_data"])
    assert inputs["log"]["messages"] == expected["messages"]
    assert inputs["log"]["tools"] == expected["tools"]
    assert inputs["log"]["kwargs"] == {
        "temperature": 0.2, "max_tokens": 4096, "api_key": "[REDACTED]",
    }
    assert load_llm_inputs(tmp_path, log_id="log-1") == inputs
    assert load_llm_inputs(tmp_path, response_id="missing") is None


def test_exact_response_matching_not_event_order(tmp_path: Path):
    _write_event(tmp_path, 0, _log_event("second", "resp-2"))
    _write_event(tmp_path, 1, _log_event("first", "resp-1"))
    assert load_llm_inputs(tmp_path, response_id="resp-1")["log"]["response"]["id"] == "resp-1"
    assert load_llm_inputs(tmp_path, response_id="resp-2")["log"]["response"]["id"] == "resp-2"


def test_logs_do_not_leak_into_session_payload_and_actions_share_response_id(tmp_path: Path):
    _write_event(tmp_path, 0, {
        "kind": "MessageEvent", "source": "user",
        "llm_message": {"content": [{"type": "text", "text": "## Current Trigger"}]},
    })
    for index in (1, 2):
        _write_event(tmp_path, index, {
            "kind": "ActionEvent", "llm_response_id": "resp-1",
            "tool_name": "shell", "tool_call_id": f"call-{index}",
        })
    _write_event(tmp_path, 3, {
        "kind": "MessageEvent", "source": "agent", "llm_response_id": "resp-2",
        "llm_message": {"content": [{"type": "text", "text": "done"}]},
    })
    _write_event(tmp_path, 4, _log_event())
    trigger = load_turns(tmp_path)[0]
    assert [activity.llm_response_id for activity in trigger.timeline[:3]] == [
        "resp-1", "resp-1", "resp-2",
    ]
    assert trigger.timeline[-1].kind == "llm_request"
    assert trigger.timeline[-1].llm_log_id == "log-1"
    assert trigger.other_event_count == 0
    assert "earlier trigger" not in json.dumps(trigger.to_dict())
    assert "opaque-key" not in json.dumps(trigger.to_dict())


def test_failed_and_condenser_requests_available_by_log_id(tmp_path: Path):
    event = _log_event()
    event["usage_id"] = "condenser"
    event["log_data"] = json.dumps({
        "messages": [{"role": "user", "content": "Summarize full history"}],
        "error": {"type": "TimeoutError", "message": "provider timed out"},
    })
    _write_event(tmp_path, 0, event)
    inputs = load_llm_inputs(tmp_path, log_id="log-1")
    assert inputs["usage_id"] == "condenser"
    assert inputs["log"]["error"]["type"] == "TimeoutError"


@pytest.mark.parametrize("data", ["{broken", "[]", "null", "{}", '{"messages": "invalid"}', 42])
def test_corrupt_log_is_explicit_and_does_not_hide_other_captures(tmp_path: Path, data, caplog):
    event = _log_event()
    event["log_data"] = data
    _write_event(tmp_path, 0, event)
    _write_event(tmp_path, 1, _log_event("good", "resp-good"))
    with pytest.raises(ValueError, match="malformed"):
        load_llm_inputs(tmp_path, log_id="log-1")
    assert load_llm_inputs(tmp_path, response_id="resp-good") is not None
    assert "Malformed LLM completion log" in caplog.text


@pytest.mark.parametrize("selectors", [{}, {"response_id": "x", "log_id": "y"}])
def test_capture_lookup_requires_one_exact_identifier(tmp_path: Path, selectors: dict):
    with pytest.raises(ValueError, match="exactly one"):
        load_llm_inputs(tmp_path, **selectors)


def test_token_limits_and_usage_are_not_confused_with_credentials():
    redacted = redact_obj({
        "max_output_tokens": 4000, "prompt_tokens": 50, "cached_tokens": 20,
        "access_token": "opaque", "max_tokens": "opaque", "authorization": "opaque",
        "messages": [{"content": "ghp_" + "a" * 36}],
    })
    assert redacted["max_output_tokens"] == 4000
    assert redacted["prompt_tokens"] == 50
    assert redacted["cached_tokens"] == 20
    assert redacted["access_token"] == redacted["max_tokens"] == redacted["authorization"] == "[REDACTED]"
    assert "ghp_" not in redacted["messages"][0]["content"]


@pytest.mark.parametrize("api", ["chat", "responses"])
def test_real_sdk_logging_roundtrip_without_provider(tmp_path: Path, monkeypatch, api: str):
    from litellm import ModelResponse, ResponsesAPIResponse
    from openhands.sdk import LLM, Message, TextContent
    from openhands.sdk.event.llm_completion_log import LLMCompletionLogEvent
    from openhands.sdk.llm.llm_registry import LLMRegistry

    apply_llm_registry_telemetry_callbacks()
    module = importlib.import_module("openhands.sdk.llm.llm")
    llm = LLM(
        model="gpt-4o", api_key="test-key", stream=False, num_retries=0,
        log_completions=True, log_completions_folder=str(tmp_path / "logs"),
    )
    messages = [
        Message(role="system", content=[TextContent(text="system instructions")]),
        Message(role="user", content=[TextContent(text="full event history")]),
    ]

    def persist_log(filename: str, log_data: str) -> None:
        event = LLMCompletionLogEvent(
            filename=filename, log_data=log_data, model_name=llm.model, usage_id=llm.usage_id,
        )
        _write_event(tmp_path, 0, event.model_dump(mode="json"))

    llm.telemetry.set_log_completions_callback(persist_log)
    # LocalConversation registers LLMs lazily, after the server attaches callbacks.
    LLMRegistry().add(llm)
    if api == "chat":
        response = ModelResponse(
            id="resp-sdk",
            model="gpt-4o",
            choices=[{"message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}],
            usage={"prompt_tokens": 12, "completion_tokens": 1, "total_tokens": 13},
        )
        monkeypatch.setattr(LLM, "_transport_call", lambda *args, **kwargs: response)
        result = llm.completion(messages)
    else:
        response = ResponsesAPIResponse(
            id="resp-sdk", model="gpt-4o", created_at=1, status="completed",
            output=[{
                "type": "message", "id": "msg-sdk", "role": "assistant", "status": "completed",
                "content": [{"type": "output_text", "text": "done", "annotations": []}],
            }],
            usage={"input_tokens": 12, "output_tokens": 1, "total_tokens": 13},
        )
        monkeypatch.setattr(module, "litellm_responses", lambda **kwargs: response)
        result = llm.responses(messages)
    inputs = load_llm_inputs(tmp_path, response_id=result.id)
    assert inputs is not None
    log = inputs["log"]
    if api == "chat":
        assert log["messages"][0]["content"] == [
            {"type": "text", "text": "system instructions"},
        ]
        assert "full event history" in json.dumps(log["messages"])
    else:
        assert log["instructions"] == "system instructions"
        assert "full event history" in json.dumps(log["input"])
    assert log["usage_summary"]["prompt_tokens"] == 12


def test_registration_preserves_per_llm_callbacks_and_independent_metrics():
    from unittest.mock import Mock

    from openhands.sdk import LLM
    from openhands.sdk.llm.llm_registry import LLMRegistry

    apply_llm_registry_telemetry_callbacks()
    llm = LLM(model="gpt-4o", api_key="test-key", usage_id="agent")
    condenser = llm.model_copy(update={"usage_id": "condenser"})
    assert condenser.metrics is llm.metrics
    registry = LLMRegistry()
    callbacks = []
    for configured_llm in (llm, condenser):
        log_callback, stats_callback = Mock(), Mock()
        configured_llm.telemetry.set_log_completions_callback(log_callback)
        configured_llm.telemetry.set_stats_update_callback(stats_callback)
        registry.add(configured_llm)
        callbacks.append((log_callback, stats_callback))

    assert condenser.metrics is not llm.metrics
    for configured_llm, (log_callback, stats_callback) in zip((llm, condenser), callbacks):
        assert configured_llm.telemetry._log_completions_callback is log_callback
        assert configured_llm.telemetry._stats_update_callback is stats_callback
        assert configured_llm.telemetry.metrics is configured_llm.metrics


def test_registration_patch_is_idempotent_and_preserves_duplicate_id_error():
    from openhands.sdk import LLM
    from openhands.sdk.llm.llm_registry import LLMRegistry

    apply_llm_registry_telemetry_callbacks()
    patched_add = LLMRegistry.add
    apply_llm_registry_telemetry_callbacks()
    assert LLMRegistry.add is patched_add
    registry = LLMRegistry()
    llm = LLM(model="gpt-4o", api_key="test-key")
    registry.add(llm)
    with pytest.raises(ValueError, match="already exists"):
        registry.add(llm)


def test_lazy_conversation_initialization_preserves_streaming_callbacks(tmp_path: Path):
    from contextlib import closing
    from unittest.mock import Mock

    from openhands.sdk import LLM, Agent
    from openhands.sdk.conversation.impl.local_conversation import LocalConversation

    apply_llm_registry_telemetry_callbacks()
    agent = Agent(
        llm=LLM(model="gpt-4o", api_key="test-key", log_completions=True),
        tools=[], include_default_tools=[],
    )
    with closing(LocalConversation(agent=agent, workspace=tmp_path, visualizer=None)) as conversation:
        log_callback, stats_callback = Mock(), Mock()
        conversation.agent.llm.telemetry.set_log_completions_callback(log_callback)
        conversation.agent.llm.telemetry.set_stats_update_callback(stats_callback)
        conversation.send_message("initialize without contacting a provider")
        telemetry = conversation.agent.llm.telemetry
        assert telemetry._log_completions_callback is log_callback
        assert telemetry._stats_update_callback is stats_callback
