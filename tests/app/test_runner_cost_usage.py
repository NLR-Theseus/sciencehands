from __future__ import annotations

import json
from pathlib import Path

import pytest

from sciencehands.app.base_runner import _log_token_usage, _probe_llm_api


class _TokenUsage:
    def __init__(
        self,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
        reasoning_tokens: int = 0,
    ):
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = completion_tokens
        self.cache_read_tokens = cache_read_tokens
        self.cache_write_tokens = cache_write_tokens
        self.reasoning_tokens = reasoning_tokens


class _Combined:
    def __init__(self, token_usage: _TokenUsage | None, cost: float):
        self.accumulated_token_usage = token_usage
        self.accumulated_cost = cost


class _UsageMetric:
    def __init__(self, token_usage: _TokenUsage | None, cost: float):
        self.accumulated_token_usage = token_usage
        self.accumulated_cost = cost


class _Stats:
    def __init__(self, combined: _Combined, usage_to_metrics: dict):
        self._combined = combined
        self.usage_to_metrics = usage_to_metrics

    def get_combined_metrics(self):
        return self._combined


class _Conversation:
    def __init__(self, stats: _Stats):
        self.conversation_stats = stats


class _StateWithCache:
    def __init__(self, cached_state):
        self._cached_state = cached_state


class _ConversationWithStaleCachedState:
    """Simulates RemoteConversation cache staleness during a run.

    While _cached_state is present, conversation_stats returns empty usage.
    Once _cached_state is cleared by the runner refresh path, it returns real
    usage metrics.
    """

    def __init__(self, stale_stats: _Stats, fresh_stats: _Stats):
        self._stale_stats = stale_stats
        self._fresh_stats = fresh_stats
        self._state = _StateWithCache({"execution_status": "RUNNING"})

    @property
    def conversation_stats(self):
        if self._state._cached_state is None:
            return self._fresh_stats
        return self._stale_stats


def test_probe_llm_api_uses_bedrock_safe_output_limit_and_no_thinking(monkeypatch):
    from openhands.sdk import LLM

    llm = LLM(
        model="anthropic/claude-sonnet-4-5-20250929",
        api_key="test-key",
        base_url="http://127.0.0.1:4000",
        stream=True,
        extended_thinking_budget=2048,
        reasoning_effort="high",
    )
    captured: dict = {}

    def fake_completion(self, messages, **_kwargs):
        captured["probe_llm"] = self
        captured["messages"] = messages

    monkeypatch.setattr(LLM, "completion", fake_completion)

    _probe_llm_api(llm, lambda *_: None)

    probe_llm = captured["probe_llm"]
    # Thinking must stay off: with a budget set, the SDK derives
    # budget_tokens = max_output_tokens - 1 = 1023, which Anthropic rejects.
    assert probe_llm.timeout == 10
    assert probe_llm.num_retries == 1
    assert probe_llm.max_output_tokens == 1024
    assert probe_llm.stream is False
    assert probe_llm.extended_thinking_budget is None
    assert probe_llm.reasoning_effort is None
    assert probe_llm.base_url == "http://127.0.0.1:4000"
    messages = captured["messages"]
    assert len(messages) == 1
    assert messages[0].role == "user"
    assert messages[0].content[0].text == "Reply with only OK."


def test_probe_llm_api_marks_status_and_raises_on_connection_failure(monkeypatch):
    from openhands.sdk import LLM

    llm = LLM(
        model="anthropic/claude-sonnet-4-5-20250929",
        api_key="test-key",
        base_url="http://127.0.0.1:4000",
    )

    def fail_completion(self, messages, **_kwargs):
        raise ConnectionError("connection refused")

    monkeypatch.setattr(LLM, "completion", fail_completion)
    statuses = []

    with pytest.raises(RuntimeError, match="unable to reach the LLM API"):
        _probe_llm_api(llm, lambda status, detail: statuses.append((status, detail)))

    assert statuses[0][0] == "crashed"
    assert "unable to reach the LLM API" in statuses[0][1]
    assert "connection refused" in statuses[0][1]


def test_log_token_usage_writes_atomic_snapshot(tmp_path: Path):
    usage_path = tmp_path / "usage.json"
    stats = _Stats(
        _Combined(_TokenUsage(10, 20, 3, 4, 5), 0.1234),
        {"agent": _UsageMetric(_TokenUsage(10, 20, 3, 4, 5), 0.1234)},
    )
    _log_token_usage(_Conversation(stats), "agent", usage_path=usage_path)

    assert usage_path.exists()
    assert not usage_path.with_suffix(".json.tmp").exists()
    snap = json.loads(usage_path.read_text())
    assert snap["combined"]["prompt_tokens"] == 10
    assert snap["combined"]["completion_tokens"] == 20
    assert snap["combined"]["cost"] == 0.1234


def test_log_token_usage_tracks_per_llm_breakdown(tmp_path: Path):
    usage_path = tmp_path / "usage.json"
    stats = _Stats(
        _Combined(_TokenUsage(30, 40, 0, 0, 0), 0.5),
        {
            "agent": _UsageMetric(_TokenUsage(10, 20, 1, 2, 0), 0.3),
            "condenser": _UsageMetric(_TokenUsage(20, 20, 0, 0, 1), 0.2),
        },
    )
    _log_token_usage(_Conversation(stats), "agent", usage_path=usage_path)
    snap = json.loads(usage_path.read_text())
    assert set(snap["per_llm"]) == {"agent", "condenser"}
    assert snap["per_llm"]["condenser"]["reasoning_tokens"] == 1


def test_log_token_usage_no_usage_payload_skips_snapshot(tmp_path: Path):
    # When no LLM call has completed yet (tu is None, cost 0), the snapshot
    # must NOT be written. Writing zeros causes the daemon to display the
    # misleading "(snapshot present but empty)" message mid-turn.
    usage_path = tmp_path / "usage.json"
    stats = _Stats(_Combined(None, 0.0), {"agent": _UsageMetric(None, 0.0)})
    _log_token_usage(_Conversation(stats), "agent", usage_path=usage_path)
    assert not usage_path.exists()


def test_log_token_usage_zeroed_usage_skips_snapshot(tmp_path: Path):
    # A present-but-all-zero TokenUsage is equivalent to "no completion yet".
    usage_path = tmp_path / "usage.json"
    zeros = _TokenUsage(0, 0, 0, 0, 0)
    stats = _Stats(_Combined(zeros, 0.0), {"agent": _UsageMetric(zeros, 0.0)})
    _log_token_usage(_Conversation(stats), "agent", usage_path=usage_path)
    assert not usage_path.exists()


def test_log_token_usage_write_failure_does_not_raise(tmp_path: Path, monkeypatch):
    usage_path = tmp_path / "usage.json"
    stats = _Stats(
        _Combined(_TokenUsage(1, 1, 0, 0, 0), 0.01),
        {"agent": _UsageMetric(_TokenUsage(1, 1, 0, 0, 0), 0.01)},
    )

    def _boom(*args, **kwargs):
        raise OSError("write failed")

    monkeypatch.setattr(Path, "replace", _boom)
    _log_token_usage(_Conversation(stats), "agent", usage_path=usage_path)


def test_log_token_usage_refreshes_stale_remote_cache(tmp_path: Path):
    usage_path = tmp_path / "usage.json"
    stale = _Stats(_Combined(None, 0.0), {"agent": _UsageMetric(None, 0.0)})
    fresh = _Stats(
        _Combined(_TokenUsage(7, 11, 1, 0, 0), 0.2),
        {"agent": _UsageMetric(_TokenUsage(7, 11, 1, 0, 0), 0.2)},
    )
    conv = _ConversationWithStaleCachedState(stale, fresh)

    _log_token_usage(conv, "agent", usage_path=usage_path)

    assert usage_path.exists()
    snap = json.loads(usage_path.read_text())
    assert snap["combined"]["prompt_tokens"] == 7
    assert snap["combined"]["completion_tokens"] == 11
    assert snap["combined"]["cost"] == 0.2


def test_log_token_usage_refreshes_zeroed_remote_cache(tmp_path: Path):
    # Mid-turn the cached state returns an all-zero TokenUsage rather than
    # None, so the refresh must key off emptiness, not None.
    usage_path = tmp_path / "usage.json"
    zeros = _TokenUsage(0, 0, 0, 0, 0)
    stale = _Stats(_Combined(zeros, 0.0), {"agent": _UsageMetric(zeros, 0.0)})
    live = _TokenUsage(78970, 2461, 69120, 0, 1792)
    fresh = _Stats(_Combined(live, 0.0091), {"agent": _UsageMetric(live, 0.0091)})
    conv = _ConversationWithStaleCachedState(stale, fresh)

    _log_token_usage(conv, "cosolver", label="in-progress", usage_path=usage_path)

    assert usage_path.exists()
    snap = json.loads(usage_path.read_text())
    assert snap["label"] == "in-progress"
    assert snap["combined"]["prompt_tokens"] == 78970
    assert snap["combined"]["completion_tokens"] == 2461
    assert snap["combined"]["cost"] == 0.0091
