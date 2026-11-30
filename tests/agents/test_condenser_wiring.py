"""Deterministic tests for the LLMSummarizingCondenser wiring in
``sciencehands.agents``.

These run in <1s with no real LLM calls. They cover three things you'd want
to know before trusting condensation in production:

1. ``_build_default_condenser`` picks the right ``max_tokens`` per model
   (and honors the env-var override).
2. The condenser instance has ``usage_id="condenser"`` on its LLM so that
   condensation cost lands in its own bucket of the per-LLM token log.
3. End-to-end on a synthetic conversation: the condenser correctly decides
   to condense (via Reason.EVENTS *and* Reason.TOKENS), calls its LLM
   exactly once, and returns a Condensation event with non-empty
   ``forgotten_event_ids``.

If these three pass, the path from `agents.py` through the SDK into a real
``Condensation`` event is sound. Whether it *fires* in a given live session
depends on whether that session's view actually crosses the threshold — see
``SCIENCEHANDS_CONDENSER_*_OVERRIDE`` for a way to force it in a real run.
"""

from __future__ import annotations

import os
from collections.abc import Sequence

import pytest

from openhands.sdk.context.condenser.llm_summarizing_condenser import (
    LLMSummarizingCondenser,
    Reason,
)
from openhands.sdk.context.view import View
from openhands.sdk.event.condenser import Condensation
from openhands.sdk.event.llm_convertible.message import MessageEvent
from openhands.sdk.llm import LLM, Message, TextContent

from sciencehands.agents import (
    _CONDENSER_MAX_TOKENS_BY_MODEL,
    ScienceHandsSummarizingCondenser,
    _build_default_condenser,
    _condenser_max_size,
    _condenser_max_tokens_for,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_llm(model: str = "claude-sonnet-4-6") -> LLM:
    return LLM(model=model, api_key="test-key", usage_id="agent")


def _make_event(i: int, source: str = "user") -> MessageEvent:
    return MessageEvent(
        source=source,
        llm_message=Message(role="user", content=[TextContent(text=f"event {i}")]),
    )


class _StubLLMResponse:
    """Mimics the minimal shape of openhands.sdk.llm.LLMResponse needed by
    ``_generate_condensation``: ``.id`` + ``.message.content[0].text``.
    """

    def __init__(self, summary: str = "summary text"):
        self.id = "stub-response-id"
        self.message = Message(role="assistant", content=[TextContent(text=summary)])


def _patch_completion(llm: LLM, calls: list) -> None:
    """Replace ``llm.completion`` so it records each call and returns canned
    output, without ever hitting the network."""

    def _fake_completion(*, messages, **kwargs):
        calls.append({"messages": messages, "kwargs": kwargs})
        return _StubLLMResponse(summary="condensed-summary")

    # LLM is a pydantic model; bypass its __setattr__ validation.
    object.__setattr__(llm, "completion", _fake_completion)


def _patch_token_count(llm: LLM, per_msg_tokens: int = 1000) -> None:
    """Make ``llm.get_token_count`` return ``per_msg_tokens * len(messages)``.

    Avoids litellm's real tokenizer (which requires network + model files in
    some cases) and gives us a tunable, deterministic token count.
    """

    def _fake_count(messages):
        return per_msg_tokens * len(messages)

    object.__setattr__(llm, "get_token_count", _fake_count)


# ---------------------------------------------------------------------------
# 1) max_tokens / max_size selection
# ---------------------------------------------------------------------------


def test_max_tokens_matches_per_model_map_for_sonnet():
    assert (
        _condenser_max_tokens_for(_make_llm("claude-sonnet-4-6"))
        == _CONDENSER_MAX_TOKENS_BY_MODEL["claude-sonnet-4-6"]
    )


def test_max_tokens_matches_for_bedrock_long_name():
    # The bedrock model id is the literal key in the map.
    bedrock = "us.anthropic.claude-sonnet-4-5-20250929-v1:0"
    assert _condenser_max_tokens_for(_make_llm(bedrock)) == 920_000


def test_max_tokens_falls_back_for_unknown_model():
    # Unknown model -> conservative default, not zero or KeyError.
    val = _condenser_max_tokens_for(_make_llm("some-future-model"))
    assert val > 0


def test_max_tokens_override_env_var(monkeypatch):
    monkeypatch.setenv("SCIENCEHANDS_CONDENSER_MAX_TOKENS_OVERRIDE", "12345")
    assert _condenser_max_tokens_for(_make_llm("claude-sonnet-4-6")) == 12345


def test_max_tokens_override_rejected_when_unparseable(monkeypatch):
    monkeypatch.setenv("SCIENCEHANDS_CONDENSER_MAX_TOKENS_OVERRIDE", "not-an-int")
    with pytest.raises(ValueError, match="SCIENCEHANDS_CONDENSER_MAX_TOKENS_OVERRIDE"):
        _condenser_max_tokens_for(_make_llm("claude-sonnet-4-6"))


def test_max_size_default_and_override(monkeypatch):
    monkeypatch.delenv("SCIENCEHANDS_CONDENSER_MAX_SIZE_OVERRIDE", raising=False)
    assert _condenser_max_size() == 240

    monkeypatch.setenv("SCIENCEHANDS_CONDENSER_MAX_SIZE_OVERRIDE", "17")
    assert _condenser_max_size() == 17


# ---------------------------------------------------------------------------
# 2) usage_id / instance shape
# ---------------------------------------------------------------------------


def test_built_condenser_has_separate_usage_id():
    agent_llm = _make_llm("claude-sonnet-4-6")
    cond = _build_default_condenser(agent_llm)
    assert isinstance(cond, ScienceHandsSummarizingCondenser)
    assert isinstance(cond, LLMSummarizingCondenser)
    # By default no custom prompt_filename is set, so it uses the OH SDK prompt.
    assert cond.prompt_filename is None
    # The agent LLM stays "agent"; the condenser's copy is rebranded
    # so per-LLM token logs split correctly.
    assert agent_llm.usage_id == "agent"
    assert cond.llm.usage_id == "condenser"
    # max_tokens propagates from the per-model map.
    assert cond.max_tokens == _CONDENSER_MAX_TOKENS_BY_MODEL["claude-sonnet-4-6"]


def test_custom_prompt_filename_renders_into_condenser_call(tmp_path):
    custom_prompt = tmp_path / "custom_summarizer.aa.j2"
    custom_prompt.write_text(
        "CUSTOM_HEADER\n{% for event in events %}[{{ event }}]\n{% endfor %}",
        encoding="utf-8",
    )

    agent_llm = _make_llm("claude-sonnet-4-6")
    _patch_token_count(agent_llm, per_msg_tokens=10)

    cond = ScienceHandsSummarizingCondenser(
        llm=agent_llm.model_copy(update={"usage_id": "condenser"}),
        max_size=8,
        max_tokens=10_000_000,
        keep_first=2,
        prompt_filename=str(custom_prompt),
    )
    calls: list = []
    _patch_completion(cond.llm, calls)

    view = View(events=[_make_event(i) for i in range(20)])
    result = cond.get_condensation(view, agent_llm=agent_llm)

    assert len(calls) == 1
    sent_text = calls[0]["messages"][0].content[0].text
    assert sent_text.startswith("CUSTOM_HEADER")
    assert isinstance(result, Condensation)


def test_condenser_round_trip_serialization_preserves_subclass_and_prompt():
    from openhands.sdk.context.condenser.base import CondenserBase

    agent_llm = _make_llm("claude-sonnet-4-6")
    cond = _build_default_condenser(
        agent_llm, prompt_filename="/custom/path/summarizing_prompt.aa.j2"
    )
    dumped = cond.model_dump()
    assert dumped["kind"] == "ScienceHandsSummarizingCondenser"
    assert dumped["prompt_filename"] == "/custom/path/summarizing_prompt.aa.j2"

    restored = CondenserBase.model_validate(dumped)
    assert isinstance(restored, ScienceHandsSummarizingCondenser)
    assert restored.prompt_filename == "/custom/path/summarizing_prompt.aa.j2"


def test_built_condenser_respects_size_override(monkeypatch):
    monkeypatch.setenv("SCIENCEHANDS_CONDENSER_MAX_SIZE_OVERRIDE", "30")
    cond = _build_default_condenser(_make_llm("claude-sonnet-4-6"))
    assert cond.max_size == 30


# ---------------------------------------------------------------------------
# 3) End-to-end: trigger reasons + actual condensation call
# ---------------------------------------------------------------------------


def test_reason_events_triggers_when_view_exceeds_max_size():
    agent_llm = _make_llm()
    _patch_token_count(agent_llm, per_msg_tokens=10)  # keep tokens low so
    # Reason.TOKENS does NOT fire, isolating Reason.EVENTS.

    cond = LLMSummarizingCondenser(
        llm=agent_llm.model_copy(update={"usage_id": "condenser"}),
        max_size=10,
        max_tokens=10_000_000,  # effectively infinite
        keep_first=2,
    )
    view = View(events=[_make_event(i) for i in range(20)])  # 20 > max_size=10
    reasons = cond.get_condensation_reasons(view, agent_llm=agent_llm)
    assert reasons == {Reason.EVENTS}


def test_reason_tokens_triggers_when_view_exceeds_max_tokens():
    agent_llm = _make_llm()
    # 5 events * 1000 tokens/msg = 5000 > max_tokens=4000
    _patch_token_count(agent_llm, per_msg_tokens=1000)

    cond = LLMSummarizingCondenser(
        llm=agent_llm.model_copy(update={"usage_id": "condenser"}),
        max_size=1000,  # well above the view size, so EVENTS won't fire
        max_tokens=4000,
        keep_first=2,
    )
    view = View(events=[_make_event(i) for i in range(5)])
    reasons = cond.get_condensation_reasons(view, agent_llm=agent_llm)
    assert reasons == {Reason.TOKENS}


def test_no_reasons_when_under_thresholds():
    agent_llm = _make_llm()
    _patch_token_count(agent_llm, per_msg_tokens=10)

    cond = LLMSummarizingCondenser(
        llm=agent_llm.model_copy(update={"usage_id": "condenser"}),
        max_size=100,
        max_tokens=100_000,
        keep_first=2,
    )
    view = View(events=[_make_event(i) for i in range(5)])
    assert cond.get_condensation_reasons(view, agent_llm=agent_llm) == set()


def test_get_condensation_invokes_condenser_llm_and_returns_event():
    """The critical path: when the view exceeds max_size, the condenser
    actually calls its own LLM and produces a Condensation event whose
    forgotten_event_ids is non-empty.

    If this passes, the SDK plumbing we depend on is intact end-to-end.
    """
    agent_llm = _make_llm()
    _patch_token_count(agent_llm, per_msg_tokens=10)

    condenser_llm = agent_llm.model_copy(update={"usage_id": "condenser"})
    calls: list = []
    _patch_completion(condenser_llm, calls)

    cond = LLMSummarizingCondenser(
        llm=condenser_llm,
        max_size=8,
        max_tokens=10_000_000,
        keep_first=2,
    )

    view = View(events=[_make_event(i) for i in range(20)])
    result = cond.get_condensation(view, agent_llm=agent_llm)

    # The condenser's LLM was called exactly once (the summarizer call).
    assert len(calls) == 1
    # And it produced a Condensation event with forgotten events.
    assert isinstance(result, Condensation)
    assert len(result.forgotten_event_ids) > 0
    # ``keep_first`` is respected: the first 2 event ids must NOT be forgotten.
    kept_first_ids = {view.events[0].id, view.events[1].id}
    assert kept_first_ids.isdisjoint(set(result.forgotten_event_ids))


def test_build_default_condenser_then_condense_round_trip():
    """Smoke test of the production builder: ``_build_default_condenser``
    + a forced-low max_size override + a synthetic view should produce a
    real Condensation. Proves the override knob actually trips the path
    in the same constructor used by every Agent."""
    agent_llm = _make_llm("claude-sonnet-4-6")
    _patch_token_count(agent_llm, per_msg_tokens=10)

    # SDK validator requires max_size // 2 > keep_first (=2 here), so the
    # smallest legal override with the default keep_first is 8.
    os.environ["SCIENCEHANDS_CONDENSER_MAX_SIZE_OVERRIDE"] = "8"
    try:
        cond = _build_default_condenser(agent_llm)
    finally:
        os.environ.pop("SCIENCEHANDS_CONDENSER_MAX_SIZE_OVERRIDE", None)

    calls: list = []
    _patch_completion(cond.llm, calls)

    view = View(events=[_make_event(i) for i in range(20)])
    result = cond.get_condensation(view, agent_llm=agent_llm)

    assert len(calls) == 1
    assert isinstance(result, Condensation)
    assert len(result.forgotten_event_ids) > 0


# ---------------------------------------------------------------------------
# 4) Backported 1.58.1 features on ScienceHandsSummarizingCondenser
# ---------------------------------------------------------------------------


def test_condenser_disables_streaming_on_its_llm():
    streaming_llm = LLM(model="claude-sonnet-4-6", api_key="test-key", stream=True)
    cond = _build_default_condenser(streaming_llm)
    assert streaming_llm.stream is True
    assert cond.llm.stream is False


def test_reason_tokens_is_hard_requirement_while_events_is_soft():
    from openhands.sdk.context.condenser.base import CondensationRequirement

    agent_llm = _make_llm()
    cond = ScienceHandsSummarizingCondenser(
        llm=agent_llm.model_copy(update={"usage_id": "condenser"}),
        max_size=10,
        max_tokens=4000,
        keep_first=2,
    )

    # Event-only pressure -> SOFT
    _patch_token_count(agent_llm, per_msg_tokens=10)
    view_events = View(events=[_make_event(i) for i in range(20)])
    assert (
        cond.condensation_requirement(view_events, agent_llm=agent_llm)
        == CondensationRequirement.SOFT
    )

    # Token pressure -> HARD (triggers hard_context_reset fallback on failure)
    _patch_token_count(agent_llm, per_msg_tokens=1000)
    view_tokens = View(events=[_make_event(i) for i in range(5)])
    assert (
        cond.condensation_requirement(view_tokens, agent_llm=agent_llm)
        == CondensationRequirement.HARD
    )


def test_hard_context_reset_preserves_leading_system_prompt_and_retries():
    from openhands.sdk.event.llm_convertible import SystemPromptEvent

    agent_llm = _make_llm()
    _patch_token_count(agent_llm, per_msg_tokens=1000)

    cond = ScienceHandsSummarizingCondenser(
        llm=agent_llm.model_copy(update={"usage_id": "condenser"}),
        max_size=100,
        max_tokens=2000,
        keep_first=2,
        hard_context_reset_max_retries=3,
    )

    attempts: list[int] = []

    def _flaky_completion(*, messages, **kwargs):
        attempts.append(len(messages[0].content[0].text))
        if len(attempts) == 1:
            raise RuntimeError("context length exceeded on first attempt")
        return _StubLLMResponse(summary="hard-reset-summary")

    object.__setattr__(cond.llm, "completion", _flaky_completion)

    sys_event = SystemPromptEvent(
        source="agent",
        system_prompt=TextContent(text="system prompt"),
        tools=[],
    )
    user_events = [_make_event(i) for i in range(4)]
    view = View(events=[sys_event, *user_events])

    result = cond.hard_context_reset(view, agent_llm=agent_llm)
    assert isinstance(result, Condensation)
    # Leading SystemPromptEvent is preserved; summary is inserted right after it (offset 1).
    assert sys_event.id not in set(result.forgotten_event_ids)
    assert set(result.forgotten_event_ids) == {e.id for e in user_events}
    assert result.summary_offset == 1
    assert len(attempts) == 2


def test_token_pressure_falls_back_to_hard_context_reset_when_normal_fails():
    from openhands.sdk.event.llm_convertible import SystemPromptEvent

    agent_llm = _make_llm()
    _patch_token_count(agent_llm, per_msg_tokens=2000)

    cond = ScienceHandsSummarizingCondenser(
        llm=agent_llm.model_copy(update={"usage_id": "condenser"}),
        max_size=100,
        max_tokens=3000,
        keep_first=2,
    )
    calls: list = []
    _patch_completion(cond.llm, calls)

    # With only 2 events and keep_first=2, normal _get_forgotten_events computes
    # 0 events to forget and raises NoCondensationAvailableException; condense()
    # must recover via hard_context_reset() because Reason.TOKENS is HARD.
    sys_event = SystemPromptEvent(
        source="agent",
        system_prompt=TextContent(text="system prompt"),
        tools=[],
    )
    e1 = _make_event(1)
    view = View(events=[sys_event, e1])

    result = cond.condense(view, agent_llm=agent_llm)
    assert isinstance(result, Condensation)
    assert sys_event.id not in set(result.forgotten_event_ids)
    assert set(result.forgotten_event_ids) == {e1.id}
    assert result.summary_offset == 1


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
