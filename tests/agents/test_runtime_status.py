from __future__ import annotations

import inspect
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from openhands.sdk import Agent, LLM
from openhands.sdk.agent import agent as agent_module
from openhands.sdk.context.condenser.llm_summarizing_condenser import LLMSummarizingCondenser
from openhands.sdk.context.condenser import llm_summarizing_condenser
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.event.condenser import Condensation
from openhands.sdk.event.llm_convertible.message import MessageEvent
from openhands.sdk.llm import Message, TextContent

from sciencehands import runtime_status as status


@pytest.fixture
def completion_backend():
    def complete(*args, **kwargs):
        return SimpleNamespace(
            id="response",
            message=Message(role="assistant", content=[TextContent(text="done")]),
        )

    return Mock(side_effect=complete)


@pytest.fixture
def patched_sdk(monkeypatch, completion_backend):
    monkeypatch.setenv(status.RUNTIME_STATUS_ENV, "true")
    monkeypatch.delenv(status.BUDGET_PATH_ENV, raising=False)
    monkeypatch.setattr(status, "_APPLIED", False)
    monkeypatch.setattr(LocalConversation, "run", inspect.unwrap(LocalConversation.run))
    monkeypatch.setattr(agent_module.Agent, "step", inspect.unwrap(agent_module.Agent.step))
    monkeypatch.setattr(
        LLM, "_apply_prompt_caching", inspect.unwrap(LLM._apply_prompt_caching)
    )
    monkeypatch.setattr(status, "get_total_token_count", lambda events, llm: 500)
    monkeypatch.setattr(
        llm_summarizing_condenser, "get_total_token_count", lambda events, llm: 100
    )

    def unexpected_llm_call(*args, **kwargs):
        raise AssertionError("Unexpected unmocked LLM call")

    monkeypatch.setattr(LLM, "completion", unexpected_llm_call)
    monkeypatch.setattr(LLM, "responses", unexpected_llm_call)
    calls = []

    def completion(llm, messages, tools=None, on_token=None):
        calls.append(messages)
        return completion_backend(llm, messages, tools=tools, on_token=on_token)

    monkeypatch.setattr(agent_module, "make_llm_completion", completion)
    status.apply_runtime_status()
    return calls


def _conversation(tmp_path, limit=5):
    agent = Agent(
        llm=LLM(model="gpt-4o", api_key="test", usage_id="agent"),
        tools=[],
        condenser=LLMSummarizingCondenser(
            llm=LLM(model="gpt-4o", api_key="test", usage_id="condenser"),
            max_tokens=1000,
            max_size=240,
        ),
    )
    conversation = LocalConversation(
        agent=agent, workspace=tmp_path, persistence_dir=None,
        max_iteration_per_run=limit, stuck_detection=False, visualizer=None,
    )
    conversation.send_message("task")
    return conversation


def _text(message):
    return "\n".join(content.text for content in message.content if isinstance(content, TextContent))


def test_transient_status_and_reset(tmp_path, patched_sdk):
    conversation = _conversation(tmp_path)
    conversation.run()
    first = patched_sdk[0]
    assert "Estimated tokens until compression threshold: 500" in _text(first[-1])
    assert "Events before compression threshold: 238" in _text(first[-1])
    assert "including this step: 5" in _text(first[-1])
    assert "no host wait deadline" in _text(first[-1])
    assert first[0].role == "system"
    assert _text(first[-2]) == "task"
    assert not any(
        "<runtime_status>" in str(event) for event in conversation.state.events
    )
    assert status._RUN_BUDGET.get() is None
    conversation.send_message("another task")
    conversation.run()
    assert not any("<runtime_status>" in _text(m) for m in patched_sdk[-1])


def test_disabled_is_unchanged(tmp_path, patched_sdk, monkeypatch):
    monkeypatch.setenv(status.RUNTIME_STATUS_ENV, "false")
    conversation = _conversation(tmp_path)
    conversation.run()
    assert len(patched_sdk[0]) == 2
    assert not any("<runtime_status>" in _text(m) for m in patched_sdk[0])


def test_patch_is_idempotent(patched_sdk):
    before = (
        LocalConversation.run,
        Agent.step,
        agent_module.make_llm_completion,
        LLM._apply_prompt_caching,
    )
    status.apply_runtime_status()
    assert before == (
        LocalConversation.run,
        Agent.step,
        agent_module.make_llm_completion,
        LLM._apply_prompt_caching,
    )


def test_status_message_does_not_move_prompt_cache_breakpoint(tmp_path, patched_sdk):
    conversation = _conversation(tmp_path)
    conversation.run()
    messages = patched_sdk[0]

    conversation.agent.llm._apply_prompt_caching(messages)

    assert messages[-2].content[-1].cache_prompt is True
    assert messages[-1].content[-1].cache_prompt is False


def test_compression_step_consumes_iteration(tmp_path, patched_sdk, monkeypatch):
    conversation = _conversation(tmp_path)
    original_prepare = agent_module.prepare_llm_messages
    preparations = 0

    def prepare(events, **kwargs):
        nonlocal preparations
        preparations += 1
        if preparations == 1:
            return Condensation(
                forgotten_event_ids=[], summary="summary", summary_offset=1,
                llm_response_id="summary-response",
            )
        return original_prepare(events, **kwargs)

    monkeypatch.setattr(agent_module, "prepare_llm_messages", prepare)
    conversation.run()
    assert preparations == 2
    assert len(patched_sdk) == 1
    assert "including this step: 4" in _text(patched_sdk[0][-1])


def test_iteration_limit_is_preserved(tmp_path, patched_sdk, monkeypatch):
    monkeypatch.setattr(
        status, "get_total_token_count",
        lambda events, llm: [500, 750, 950][len(patched_sdk)],
    )
    original = agent_module.make_llm_completion

    def empty_completion(*args, **kwargs):
        response = original(*args, **kwargs)
        response.message = Message(role="assistant", content=[])
        return response

    monkeypatch.setattr(agent_module, "make_llm_completion", empty_completion)
    conversation = _conversation(tmp_path, limit=3)
    conversation.run()
    assert len(patched_sdk) == 3
    assert [
        f"including this step: {n}" in _text(messages[-1])
        for n, messages in zip([3, 2, 1], patched_sdk)
    ] == [True, True, True]
    assert any(
        getattr(event, "code", None) == "MaxIterationsReached"
        for event in conversation.state.events
    )


@pytest.mark.parametrize("count", [0, 1000, 1100])
def test_unavailable_and_clamped_tokens(tmp_path, patched_sdk, monkeypatch, count, caplog):
    monkeypatch.setattr(status, "get_total_token_count", lambda events, llm: count)
    conversation = _conversation(tmp_path)
    message = status._status_message(status._RunBudget(conversation, None))
    expected = "unavailable" if count == 0 else "0"
    assert f"Estimated tokens until compression threshold: {expected}" in _text(message)
    if count == 0:
        assert "token headroom unavailable" in caplog.text


def test_active_view_not_full_history(tmp_path, patched_sdk):
    conversation = _conversation(tmp_path)
    event = MessageEvent(
        source="user",
        llm_message=Message(role="user", content=[TextContent(text="forgotten")]),
    )
    conversation._on_event(event)
    conversation._on_event(
        Condensation(
            forgotten_event_ids=[event.id], summary="summary", summary_offset=1,
            llm_response_id="summary-response",
        )
    )
    budget = status._RunBudget(conversation, None)
    assert len(conversation.state.events) == 4
    assert "Events before compression threshold: 237" in _text(status._status_message(budget))


def test_concurrent_run_budgets_are_isolated(tmp_path, patched_sdk, monkeypatch):
    barrier = threading.Barrier(2)
    original = agent_module.make_llm_completion

    def synchronized_completion(*args, **kwargs):
        barrier.wait(timeout=10)
        return original(*args, **kwargs)

    monkeypatch.setattr(agent_module, "make_llm_completion", synchronized_completion)
    first_dir, second_dir = tmp_path / "first", tmp_path / "second"
    first_dir.mkdir()
    second_dir.mkdir()
    conversations = [_conversation(first_dir, 3), _conversation(second_dir, 7)]
    with ThreadPoolExecutor(max_workers=2) as executor:
        list(executor.map(lambda conversation: conversation.run(), conversations))
    assert sorted(
        "including this step: 3" in _text(messages[-1]) for messages in patched_sdk
    ) == [False, True]
    assert any("including this step: 7" in _text(messages[-1]) for messages in patched_sdk)


def test_deadline_conversion(tmp_path, patched_sdk, monkeypatch):
    conversation = _conversation(tmp_path)
    path = tmp_path / "run.json"
    path.write_text(json.dumps({"conversation_id": str(conversation.id), "deadline_unix": 1050}))
    monkeypatch.setenv(status.BUDGET_PATH_ENV, str(path))
    monkeypatch.setattr(status.time, "time", lambda: 1000)
    monkeypatch.setattr(status.time, "monotonic", lambda: 100)
    assert status._read_deadline(conversation) == 150
    assert "50.0 seconds" in _text(status._status_message(status._RunBudget(conversation, 150)))
    assert "0.0 seconds" in _text(status._status_message(status._RunBudget(conversation, 90)))
    path.write_text(json.dumps({"conversation_id": "different", "deadline_unix": 1050}))
    assert status._read_deadline(conversation) is None


def test_unlimited_deadline(tmp_path, patched_sdk, monkeypatch, caplog):
    conversation = _conversation(tmp_path)
    path = tmp_path / "run.json"
    path.write_text(json.dumps({
        "conversation_id": str(conversation.id), "deadline_unix": None,
    }))
    monkeypatch.setenv(status.BUDGET_PATH_ENV, str(path))
    deadline = status._read_deadline(conversation)
    assert deadline == float("inf")
    assert "Estimated host wait timeout remaining: unlimited" in _text(
        status._status_message(status._RunBudget(conversation, deadline))
    )
    assert "deadline unavailable" not in caplog.text


@pytest.mark.parametrize("payload", ["invalid", "{}", '{"conversation_id": null}'])
def test_invalid_deadline_is_reported(tmp_path, patched_sdk, monkeypatch, payload, caplog):
    conversation = _conversation(tmp_path)
    path = tmp_path / "run.json"
    path.write_text(payload)
    monkeypatch.setenv(status.BUDGET_PATH_ENV, str(path))
    assert status._read_deadline(conversation) is None
    assert "deadline unavailable" in caplog.text


def test_invalid_setting_is_rejected(monkeypatch):
    monkeypatch.setenv(status.RUNTIME_STATUS_ENV, "maybe")
    with pytest.raises(ValueError, match="expected a boolean"):
        status.runtime_status_enabled()


def test_enabled_by_default(monkeypatch):
    from sciencehands import settings

    monkeypatch.delenv(status.RUNTIME_STATUS_ENV, raising=False)
    assert status.runtime_status_enabled()
    setting = next(s for s in settings.SETTINGS if s.name == status.RUNTIME_STATUS_ENV)
    assert setting.default == "true"
    assert status.RUNTIME_STATUS_ENV in settings.runner_env_keys()
    assert status.RUNTIME_STATUS_ENV in settings.agent_env_keys()


def test_no_status_outside_run(tmp_path, patched_sdk):
    conversation = _conversation(tmp_path)
    agent_module.make_llm_completion(conversation.agent.llm, [])
    assert patched_sdk == [[]]


def test_real_condensation_does_not_receive_status(tmp_path, patched_sdk, monkeypatch):
    conversation = _conversation(tmp_path)
    conversation.agent.condenser.max_size = 7
    for i in range(10):
        conversation.send_message(f"message {i}")
    summary_requests = []

    def summarize(self, *, messages, **kwargs):
        summary_requests.append(messages)
        return SimpleNamespace(
            id="summary-response",
            message=Message(role="assistant", content=[TextContent(text="summary")]),
        )

    monkeypatch.setattr(LLM, "completion", summarize)
    conversation.run()
    assert summary_requests
    assert not any(
        "<runtime_status>" in _text(message)
        for messages in summary_requests for message in messages
    )
    assert len(patched_sdk) == 1
    assert "including this step: 4" in _text(patched_sdk[0][-1])
    assert "Events before compression threshold: 4" in _text(patched_sdk[0][-1])


def test_failed_run_cleans_up_context(tmp_path, patched_sdk, monkeypatch):
    from openhands.sdk.conversation.exceptions import ConversationRunError

    def fail(*args, **kwargs):
        raise ValueError("completion failed")

    monkeypatch.setattr(agent_module, "make_llm_completion", fail)
    conversation = _conversation(tmp_path)
    with pytest.raises(ConversationRunError, match="completion failed"):
        conversation.run()
    assert status._RUN_BUDGET.get() is None
    assert not status._IN_AGENT_STEP.get()


@pytest.mark.parametrize("prior_progress", ["absent", "same-cycle", "previous-cycle"])
def test_failed_completion_retries_status(
    tmp_path, patched_sdk, completion_backend, monkeypatch, prior_progress,
):
    from dataclasses import replace
    from openhands.sdk.conversation.exceptions import ConversationRunError

    conversation = _conversation(tmp_path)
    if prior_progress != "absent":
        conversation.run()
        conversation.send_message("next task")
    if prior_progress == "previous-cycle":
        conversation._on_event(
            Condensation(
                forgotten_event_ids=[], summary="summary", summary_offset=1,
                llm_response_id="summary-response",
            )
        )
    previous = status._COMPRESSION_PROGRESS.get(conversation)
    previous = replace(previous) if previous is not None else None
    monkeypatch.setattr(status, "get_total_token_count", lambda events, llm: 950)
    wrapper = agent_module.make_llm_completion
    complete = completion_backend.side_effect
    completion_backend.side_effect = ValueError("request failed before dispatch")
    with pytest.raises(ConversationRunError, match="request failed before dispatch"):
        conversation.run()
    assert agent_module.make_llm_completion is wrapper
    assert "<runtime_status>" in _text(patched_sdk[-1][-1])
    assert status._COMPRESSION_PROGRESS.get(conversation) == previous
    assert status._RUN_BUDGET.get() is None
    assert not status._IN_AGENT_STEP.get()

    completion_backend.side_effect = complete
    conversation.send_message("retry")
    conversation.run()
    assert "<runtime_status>" in _text(patched_sdk[-1][-1])
    progress = status._COMPRESSION_PROGRESS[conversation]
    assert progress.reported_threshold == 0.95
    condensations = [
        event.id for event in conversation.state.events
        if isinstance(event, Condensation)
    ]
    assert progress.condensation_id == (condensations[-1] if condensations else None)
    conversation.send_message("another turn")
    conversation.run()
    assert not any("<runtime_status>" in _text(m) for m in patched_sdk[-1])


def test_message_during_run_does_not_reset_iterations(tmp_path, patched_sdk, monkeypatch):
    monkeypatch.setattr(
        status, "get_total_token_count",
        lambda events, llm: [500, 750][len(patched_sdk)],
    )
    conversation = _conversation(tmp_path)
    original = agent_module.make_llm_completion

    def completion(*args, **kwargs):
        response = original(*args, **kwargs)
        if len(patched_sdk) == 1:
            conversation.send_message("arrived during run")
            response.message = Message(role="assistant", content=[])
        return response

    monkeypatch.setattr(agent_module, "make_llm_completion", completion)
    conversation.run()
    assert len(patched_sdk) == 2
    assert "including this step: 5" in _text(patched_sdk[0][-1])
    assert "including this step: 4" in _text(patched_sdk[1][-1])


@pytest.mark.parametrize("resource", ["tokens", "events"])
def test_threshold_crossings(tmp_path, patched_sdk, monkeypatch, resource):
    conversation = _conversation(tmp_path)
    utilization = 0
    monkeypatch.setattr(
        status, "get_total_token_count", lambda events, llm: utilization * 10,
    )
    if resource == "events":
        monkeypatch.setattr(status, "get_total_token_count", lambda events, llm: 100)
        conversation.agent.condenser.max_size = 100
    for utilization, expected in [
        (49, False), (50, True), (51, False), (74, False),
        (75, True), (76, False), (94, False), (95, True), (100, False),
    ]:
        if resource == "events":
            while len(status.View.from_events(conversation.state.events)) < utilization:
                conversation.send_message("increase event utilization")
        assert status._status_due(conversation) is expected


def test_repeated_completions_do_not_repeat_status(tmp_path, patched_sdk, monkeypatch):
    original = agent_module.make_llm_completion

    def empty_completion(*args, **kwargs):
        response = original(*args, **kwargs)
        response.message = Message(role="assistant", content=[])
        return response

    monkeypatch.setattr(agent_module, "make_llm_completion", empty_completion)
    conversation = _conversation(tmp_path, limit=3)
    conversation.run()
    assert [
        any("<runtime_status>" in _text(m) for m in messages)
        for messages in patched_sdk
    ] == [True, False, False]


def test_utilization_drop_does_not_rearm(tmp_path, patched_sdk, monkeypatch):
    conversation = _conversation(tmp_path)
    assert status._status_due(conversation)
    monkeypatch.setattr(status, "get_total_token_count", lambda events, llm: 100)
    assert not status._status_due(conversation)
    monkeypatch.setattr(status, "get_total_token_count", lambda events, llm: 500)
    assert not status._status_due(conversation)


def test_compaction_rearms_during_run(tmp_path, patched_sdk, monkeypatch):
    original_prepare = agent_module.prepare_llm_messages
    original_completion = agent_module.make_llm_completion
    preparations = 0

    def prepare(events, **kwargs):
        nonlocal preparations
        preparations += 1
        if preparations == 2:
            return Condensation(
                forgotten_event_ids=[], summary="summary", summary_offset=1,
                llm_response_id="summary-response",
            )
        return original_prepare(events, **kwargs)

    def completion(*args, **kwargs):
        response = original_completion(*args, **kwargs)
        if len(patched_sdk) == 1:
            response.message = Message(role="assistant", content=[])
        return response

    monkeypatch.setattr(agent_module, "prepare_llm_messages", prepare)
    monkeypatch.setattr(agent_module, "make_llm_completion", completion)
    conversation = _conversation(tmp_path)
    conversation.run()
    assert preparations == 3
    assert len(patched_sdk) == 2
    assert "including this step: 5" in _text(patched_sdk[0][-1])
    assert "including this step: 3" in _text(patched_sdk[1][-1])


def test_event_threshold_with_unavailable_tokens(tmp_path, patched_sdk, monkeypatch, caplog):
    conversation = _conversation(tmp_path)
    monkeypatch.setattr(status, "get_total_token_count", lambda events, llm: 0)
    for i in range(120):
        conversation.send_message(f"message {i}")
    conversation.run()
    assert "Estimated tokens until compression threshold: unavailable" in _text(
        patched_sdk[0][-1]
    )
    assert "token headroom unavailable" in caplog.text


def test_threshold_jump_is_one_notification(tmp_path, patched_sdk, monkeypatch):
    conversation = _conversation(tmp_path)
    monkeypatch.setattr(status, "get_total_token_count", lambda events, llm: 960)
    conversation.run()
    assert sum(
        "<runtime_status>" in _text(message)
        for messages in patched_sdk for message in messages
    ) == 1
    assert not status._status_due(conversation)
    assert status._COMPRESSION_PROGRESS[conversation].reported_threshold == 0.95


def test_read_deadline_retries_transient_file_not_found(tmp_path, monkeypatch):
    budget = tmp_path / "run.json"
    conversation = _conversation(tmp_path)
    monkeypatch.setenv(status.BUDGET_PATH_ENV, str(budget))
    slept: list[float] = []

    def fake_sleep(delay: float) -> None:
        slept.append(delay)
        if len(slept) == 2:
            budget.write_text(json.dumps({
                "conversation_id": str(conversation.id),
                "deadline_unix": status.time.time() + 30.0,
            }))

    monkeypatch.setattr(status.time, "sleep", fake_sleep)
    deadline = status._read_deadline(conversation)

    assert deadline is not None
    assert slept == list(status._BUDGET_READ_RETRY_DELAYS[:2])


def test_tokens_and_events_share_thresholds(tmp_path, patched_sdk, monkeypatch):
    conversation = _conversation(tmp_path)
    assert status._status_due(conversation)
    monkeypatch.setattr(status, "get_total_token_count", lambda events, llm: 100)
    for i in range(120):
        conversation.send_message(f"message {i}")
    assert not status._status_due(conversation)
    monkeypatch.setattr(status, "get_total_token_count", lambda events, llm: 750)
    assert status._status_due(conversation)
    assert not status._status_due(conversation)


def test_compaction_rearms_thresholds_across_runs(tmp_path, patched_sdk, monkeypatch):
    conversation = _conversation(tmp_path)
    conversation.run()
    assert "<runtime_status>" in _text(patched_sdk[-1][-1])
    conversation.send_message("second task")
    conversation.run()
    assert not any("<runtime_status>" in _text(m) for m in patched_sdk[-1])
    forgotten = [
        event.id for event in conversation.state.events
        if isinstance(event, MessageEvent)
    ]
    conversation._on_event(
        Condensation(
            forgotten_event_ids=forgotten, summary="summary", summary_offset=1,
            llm_response_id="summary-response",
        )
    )
    monkeypatch.setattr(status, "get_total_token_count", lambda events, llm: 100)
    assert not status._status_due(conversation)
    monkeypatch.setattr(status, "get_total_token_count", lambda events, llm: 500)
    conversation.send_message("after compaction")
    conversation.run()
    assert "<runtime_status>" in _text(patched_sdk[-1][-1])


@pytest.mark.parametrize("count", [0, 499])
def test_no_status_below_threshold(tmp_path, patched_sdk, monkeypatch, count, caplog):
    monkeypatch.setattr(status, "get_total_token_count", lambda events, llm: count)
    conversation = _conversation(tmp_path)
    conversation.run()
    assert not any("<runtime_status>" in _text(m) for m in patched_sdk[0])
    if count == 0:
        assert "token headroom unavailable" in caplog.text
