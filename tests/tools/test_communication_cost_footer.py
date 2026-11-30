from __future__ import annotations

import json
from pathlib import Path

import sciencehands.tools.communication as comm


class _Resp:
    def __init__(self, payload: dict):
        self.payload = payload

    def read(self):
        return json.dumps(self.payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def test_get_call_cost_footer_reports_cumulative_tokens(tmp_path: Path, monkeypatch):
    conv = tmp_path / "conversation_id.txt"
    model = tmp_path / "agent_model.txt"
    conv.write_text("cid123")
    model.write_text("gpt-5-mini")

    payload = {
        "stats": {
            "usage_to_metrics": {
                "agent": {
                    "accumulated_token_usage": {
                        "prompt_tokens": 130,
                        "completion_tokens": 60,
                        "cache_read_tokens": 8,
                        "cache_write_tokens": 0,
                    },
                    "accumulated_cost": 0.13,
                }
            }
        }
    }

    monkeypatch.setattr(comm, "_CONVERSATION_ID_PATH", conv)
    monkeypatch.setattr(comm, "_AGENT_MODEL_PATH", model)
    monkeypatch.setattr(
        comm.urllib.request, "urlopen", lambda *args, **kwargs: _Resp(payload)
    )
    footer = comm._get_call_cost_footer()
    assert "prompt=130" in footer
    assert "completion=60" in footer
    assert "cost=$0.1300" in footer


def test_get_call_cost_footer_returns_empty_on_timeout(tmp_path: Path, monkeypatch):
    conv = tmp_path / "conversation_id.txt"
    conv.write_text("cid123")
    monkeypatch.setattr(comm, "_CONVERSATION_ID_PATH", conv)

    def _boom(*args, **kwargs):
        raise TimeoutError("timeout")

    monkeypatch.setattr(comm.urllib.request, "urlopen", _boom)
    assert comm._get_call_cost_footer() == ""


def test_get_call_cost_footer_reports_cumulative_stats_after_conversation_reset(
    tmp_path: Path, monkeypatch
):
    """Current cumulative stats are reported after a conversation reset."""
    conv = tmp_path / "conversation_id.txt"
    conv.write_text("cid123")

    # These are the cumulative stats for the current conversation after reset.
    payload = {
        "stats": {
            "usage_to_metrics": {
                "agent": {
                    "accumulated_token_usage": {
                        "prompt_tokens": 10,
                        "completion_tokens": 5,
                        "cache_read_tokens": 0,
                        "cache_write_tokens": 0,
                    },
                    "accumulated_cost": 0.001,
                }
            }
        }
    }

    monkeypatch.setattr(comm, "_CONVERSATION_ID_PATH", conv)
    monkeypatch.setattr(comm.urllib.request, "urlopen", lambda *a, **kw: _Resp(payload))
    footer = comm._get_call_cost_footer()
    assert "prompt=10" in footer
    assert "completion=5" in footer
    assert "cost=$0.0010" in footer


def test_get_call_cost_footer_uses_fallback_pricing_when_cost_zero(
    tmp_path: Path, monkeypatch
):
    conv = tmp_path / "conversation_id.txt"
    model = tmp_path / "agent_model.txt"
    conv.write_text("cid123")
    model.write_text("gpt-5-mini")

    payload = {
        "stats": {
            "usage_to_metrics": {
                "agent": {
                    "accumulated_token_usage": {
                        "prompt_tokens": 1000,
                        "completion_tokens": 200,
                        "cache_read_tokens": 0,
                        "cache_write_tokens": 0,
                    },
                    "accumulated_cost": 0.0,
                }
            }
        }
    }

    monkeypatch.setattr(comm, "_CONVERSATION_ID_PATH", conv)
    monkeypatch.setattr(comm, "_AGENT_MODEL_PATH", model)
    monkeypatch.setattr(
        comm.urllib.request, "urlopen", lambda *args, **kwargs: _Resp(payload)
    )
    footer = comm._get_call_cost_footer()
    assert "prompt=1,000" in footer
    assert "completion=200" in footer
    assert "cost=$" in footer


def test_fallback_cost_uses_longest_model_key_match():
    # gpt-5-mini must win over gpt-5 when both substrings match.
    cost = comm._fallback_cost("litellm_proxy/gpt-5-mini", 1000, 200, 0, 0)
    expected = 1000 * 0.25e-6 + 200 * 2.0e-6
    assert cost == expected


# ---------------------------------------------------------------------------
# Edge case tests for API response shape validation
# ---------------------------------------------------------------------------


def test_stats_null_in_api_response(tmp_path: Path, monkeypatch):
    """When the API returns {"stats": null}, the current code tries
    stats.get("usage_to_metrics") which raises AttributeError (None has no .get()).
    The outer exception handler catches this and returns "", which is safe but
    indicates a silent API contract violation. This test documents the current
    behavior and validates the guard clause fix will handle it gracefully."""
    conv = tmp_path / "conversation_id.txt"
    conv.write_text("cid123")

    # API returns stats: null — this is a contract violation but can happen
    # if the OpenHands SDK hasn't initialized stats yet
    payload = {"stats": None}

    monkeypatch.setattr(comm, "_CONVERSATION_ID_PATH", conv)
    monkeypatch.setattr(
        comm.urllib.request, "urlopen", lambda *args, **kwargs: _Resp(payload)
    )
    # Should return "" safely, not raise
    footer = comm._get_call_cost_footer()
    assert footer == "", (
        "Expected empty footer when API returns stats=null, but got: {footer!r}"
    )


def test_usage_map_none_in_api_response(tmp_path: Path, monkeypatch):
    """When the API returns {"stats": {"usage_to_metrics": null}}, the current
    code tries to iterate usage_map.values() which raises AttributeError.
    This test validates the guard clause will handle it gracefully."""
    conv = tmp_path / "conversation_id.txt"
    conv.write_text("cid123")

    # API returns usage_to_metrics: null
    payload = {"stats": {"usage_to_metrics": None}}

    monkeypatch.setattr(comm, "_CONVERSATION_ID_PATH", conv)
    monkeypatch.setattr(
        comm.urllib.request, "urlopen", lambda *args, **kwargs: _Resp(payload)
    )
    # Should return "" safely, not raise
    footer = comm._get_call_cost_footer()
    assert footer == "", (
        f"Expected empty footer when API returns usage_to_metrics=null, but got: {footer!r}"
    )


def test_stats_field_responses_parametrized(tmp_path: Path, monkeypatch):
    """Parametrize over different API response shapes for the 'stats' field."""
    conv = tmp_path / "conversation_id.txt"
    conv.write_text("cid123")

    test_cases = [
        ({"stats": None}, "stats=null"),
        ({"stats": {}}, "stats=empty dict"),
        ({}, "missing stats key"),
    ]

    for payload, description in test_cases:
        monkeypatch.setattr(comm, "_CONVERSATION_ID_PATH", conv)
        monkeypatch.setattr(
            comm.urllib.request, "urlopen", lambda *args, **kwargs: _Resp(payload)
        )
        footer = comm._get_call_cost_footer()
        assert footer == "", (
            f"Expected empty footer for {description}, but got: {footer!r}"
        )


def test_initial_trigger_reports_cumulative_api_tokens_when_cost_zero(
    tmp_path: Path, monkeypatch
):
    """Fallback pricing applies to cumulative API tokens when reported cost is zero."""
    conv = tmp_path / "conversation_id.txt"
    model = tmp_path / "agent_model.txt"

    conv.write_text("cid-initial")
    model.write_text("anthropic/claude-sonnet-4-5-20250929")

    # API returns real cumulative tokens but cost=0.0 (SDK doesn't populate cost yet)
    payload = {
        "stats": {
            "usage_to_metrics": {
                "sh_cosolver": {
                    "accumulated_token_usage": {
                        "prompt_tokens": 500,
                        "completion_tokens": 200,
                        "cache_read_tokens": 0,
                        "cache_write_tokens": 0,
                    },
                    "accumulated_cost": 0.0,
                }
            }
        }
    }

    monkeypatch.setattr(comm, "_CONVERSATION_ID_PATH", conv)
    monkeypatch.setattr(comm, "_AGENT_MODEL_PATH", model)
    monkeypatch.setattr(
        comm.urllib.request, "urlopen", lambda *args, **kwargs: _Resp(payload)
    )

    footer = comm._get_call_cost_footer()

    # Footer must be non-empty and show fallback cost
    assert footer != "", (
        "Expected non-empty footer on initial trigger with tokens but cost=0.0, "
        "but got empty string. Fallback pricing should have fired."
    )
    assert "prompt=500" in footer, f"Expected prompt=500 in footer, got: {footer!r}"
    assert "completion=200" in footer, f"Expected completion=200 in footer, got: {footer!r}"
    assert "cost=$" in footer, f"Expected cost in footer, got: {footer!r}"
