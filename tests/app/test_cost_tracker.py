"""Unit tests for the deterministic (LLM-free) cost tracker.

Covers:
  - session_manager._bank_usage_snapshot folds a prior run's usage.json into
    AgentSession.banked_cost/banked_tokens before start_session() wipes it.
  - cost_tracker.aggregate_identity_costs sums an Identity's cost across
    multiple sessions (different issues, live + stopped) into one bucket, and
    rolls swe-agent + coadvisor spend into the "Co-Advisor" bucket.
  - cost_tracker.render_cost_comment_body produces a Total SH cost row.
  - cost_tracker.update_cost_tracker_comment creates the comment once, then
    edits it in place on subsequent calls using the cached node id.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sciencehands.app.base_runner import _log_token_usage
from sciencehands.app.cost_tracker import (
    _CO_ADVISOR_BUCKET,
    aggregate_identity_costs,
    render_cost_comment_body,
    update_cost_tracker_comment,
)
from sciencehands.app.data_models import AgentRole, AgentSession, SessionStatus
from sciencehands.app.session_manager import (
    SessionManager,
    SessionRegistry,
    _bank_usage_snapshot,
)

REPO = "acme/widgets"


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


def _write_usage_via_runner_snapshot(
    usage_path: Path, *, cost: float, prompt: int, completion: int
) -> None:
    usage = _TokenUsage(prompt, completion, 0, 0, 0)
    stats = _Stats(
        _Combined(usage, cost),
        {"agent": _UsageMetric(usage, cost)},
    )
    _log_token_usage(_Conversation(stats), "cosolver", usage_path=usage_path)


def _write_usage(ws_dir, cost: float, prompt: int = 100, completion: int = 50) -> None:
    ws_dir.mkdir(parents=True, exist_ok=True)
    (ws_dir / "usage.json").write_text(
        json.dumps(
            {
                "combined": {
                    "prompt_tokens": prompt,
                    "completion_tokens": completion,
                    "cache_read_tokens": 0,
                    "cache_write_tokens": 0,
                    "reasoning_tokens": 0,
                    "cost": cost,
                }
            }
        )
    )


def _session(session_id, role, *, identity=None, workspace_dir=None, status=SessionStatus.RUNNING) -> AgentSession:
    return AgentSession(
        session_id=session_id,
        role=role,
        repo=REPO,
        workspace_dir=str(workspace_dir) if workspace_dir else None,
        identity=identity,
        status=status,
    )


# ---------------------------------------------------------------------------
# Banking (fold-in before wipe)
# ---------------------------------------------------------------------------


def test_bank_usage_snapshot_folds_in_prior_totals(tmp_path):
    ws_dir = tmp_path / "ws"
    _write_usage(ws_dir, cost=1.5, prompt=1000, completion=200)
    session = _session("s1", AgentRole.COSOLVER, identity="LitAgent")

    _bank_usage_snapshot(session, str(ws_dir))

    assert session.banked_cost == pytest.approx(1.5)
    assert session.banked_tokens["prompt_tokens"] == 1000
    assert session.banked_tokens["completion_tokens"] == 200


def test_bank_usage_snapshot_accumulates_across_multiple_restarts(tmp_path):
    ws_dir = tmp_path / "ws"
    session = _session("s1", AgentRole.COSOLVER, identity="LitAgent")

    _write_usage(ws_dir, cost=1.0, prompt=100, completion=10)
    _bank_usage_snapshot(session, str(ws_dir))
    (ws_dir / "usage.json").unlink()  # simulate start_session's wipe

    _write_usage(ws_dir, cost=2.0, prompt=200, completion=20)
    _bank_usage_snapshot(session, str(ws_dir))

    assert session.banked_cost == pytest.approx(3.0)
    assert session.banked_tokens["prompt_tokens"] == 300
    assert session.banked_tokens["completion_tokens"] == 30


def test_bank_usage_snapshot_no_file_is_a_noop(tmp_path):
    session = _session("s1", AgentRole.COSOLVER, identity="LitAgent")
    _bank_usage_snapshot(session, str(tmp_path / "missing"))
    assert session.banked_cost == 0.0
    assert session.banked_tokens == {}


def test_start_session_banks_before_wiping_usage_json(tmp_path, monkeypatch):
    """start_session() must fold in the outgoing runner's usage.json before
    deleting it — otherwise resuming a cosolver loses already-spent cost."""
    import sciencehands.app.session_manager as sm

    monkeypatch.setattr(sm, "tmux_create_session", lambda **kw: None)
    monkeypatch.setattr(sm, "session_is_live", lambda _session: False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SCIENCEHANDS_RUN_ROOT", str(tmp_path / ".sciencehands_runs"))

    reg = SessionRegistry(path=tmp_path / "sessions.json")
    mgr = SessionManager(agent_role="coadvisor", registry=reg, max_cosolvers=3)
    session = _session("cosolver_acme_widgets_12", AgentRole.COSOLVER, identity="LitAgent")

    ws_dir = tmp_path / ".sciencehands_runs" / session.session_id
    _write_usage(ws_dir, cost=4.2, prompt=50, completion=5)

    mgr.start_session(session, runner_script="python run.py")

    assert session.banked_cost == pytest.approx(4.2)
    assert not (ws_dir / "usage.json").exists()


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------


@pytest.fixture
def mgr(tmp_path):
    reg = SessionRegistry(path=tmp_path / "sessions.json")
    return SessionManager(agent_role="coadvisor", registry=reg, max_cosolvers=3)


def test_aggregate_sums_one_identity_across_two_issues_and_statuses(mgr, tmp_path):
    live_ws = tmp_path / "live"
    _write_usage(live_ws, cost=1.0, prompt=10, completion=1)

    live = _session(
        "cosolver_acme_widgets_1", AgentRole.COSOLVER, identity="LitAgent", workspace_dir=live_ws
    )
    stopped = _session(
        "cosolver_acme_widgets_2",
        AgentRole.COSOLVER,
        identity="LitAgent",
        status=SessionStatus.STOPPED,
    )
    stopped.banked_cost = 2.5
    stopped.banked_tokens = {"prompt_tokens": 500, "completion_tokens": 50}

    mgr.registry.sessions[live.session_id] = live
    mgr.registry.sessions[stopped.session_id] = stopped

    buckets = aggregate_identity_costs(mgr, REPO)

    assert buckets["LitAgent"]["cost"] == pytest.approx(3.5)
    assert buckets["LitAgent"]["prompt_tokens"] == 510


def test_restart_flow_with_log_token_usage_does_not_double_count_cumulative_live_usage(
    tmp_path, monkeypatch
):
    """Integration-style restart flow:
    1) runner writes usage.json via _log_token_usage
    2) start_session banks then wipes usage.json
    3) resumed runner writes cumulative usage.json
    Aggregation should avoid counting pre-restart spend twice.
    """
    import sciencehands.app.session_manager as sm

    monkeypatch.setattr(sm, "tmux_create_session", lambda **kw: None)
    monkeypatch.setattr(sm, "session_is_live", lambda _session: False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SCIENCEHANDS_RUN_ROOT", str(tmp_path / ".sciencehands_runs"))

    reg = SessionRegistry(path=tmp_path / "sessions.json")
    mgr = SessionManager(agent_role="coadvisor", registry=reg, max_cosolvers=3)
    session = _session("sh_cosolver_acme__widgets__issue42", AgentRole.COSOLVER, identity="LitAgent")

    ws_dir = tmp_path / ".sciencehands_runs" / session.session_id
    usage_file = ws_dir / "usage.json"

    # First run snapshot that should be banked on restart.
    _write_usage_via_runner_snapshot(usage_file, cost=1.0, prompt=100, completion=10)

    # Restart: fold usage into banked totals, then wipe stale usage.json.
    mgr.start_session(session, runner_script="python run.py")
    assert session.banked_cost == pytest.approx(1.0)
    assert not usage_file.exists()

    # Resumed run writes conversation-cumulative totals via the real snapshot path.
    _write_usage_via_runner_snapshot(usage_file, cost=3.0, prompt=300, completion=30)

    buckets = aggregate_identity_costs(mgr, REPO)

    # Desired behavior: cumulative live totals already include pre-restart spend,
    # so aggregation should not add banked totals again.
    assert buckets["LitAgent"]["cost"] == pytest.approx(3.0)
    assert buckets["LitAgent"]["prompt_tokens"] == 300
    assert buckets["LitAgent"]["completion_tokens"] == 30


def test_aggregate_rolls_swe_agent_and_coadvisor_into_one_bucket(mgr, tmp_path):
    coadvisor = _session("coadvisor_acme_widgets_0", AgentRole.COADVISOR)
    coadvisor.banked_cost = 1.0
    swe = _session("swe_acme_widgets_1", AgentRole.SWE_AGENT)
    swe.banked_cost = 2.0

    mgr.registry.sessions[coadvisor.session_id] = coadvisor
    mgr.registry.sessions[swe.session_id] = swe

    buckets = aggregate_identity_costs(mgr, REPO)

    assert set(buckets) == {_CO_ADVISOR_BUCKET}
    assert buckets[_CO_ADVISOR_BUCKET]["cost"] == pytest.approx(3.0)


def test_aggregate_ignores_other_repos(mgr):
    other_repo_session = _session("cosolver_other_repo_1", AgentRole.COSOLVER, identity="LitAgent")
    other_repo_session.repo = "someone/else"
    other_repo_session.banked_cost = 99.0
    mgr.registry.sessions[other_repo_session.session_id] = other_repo_session

    assert aggregate_identity_costs(mgr, REPO) == {}


def test_generic_identity_less_cosolver_goes_to_other_bucket(mgr):
    generic = _session("cosolver_acme_widgets_5", AgentRole.COSOLVER, identity=None)
    generic.banked_cost = 0.5
    mgr.registry.sessions[generic.session_id] = generic

    buckets = aggregate_identity_costs(mgr, REPO)
    assert buckets["Other cosolvers"]["cost"] == pytest.approx(0.5)


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def test_render_cost_comment_body_includes_total_row():
    buckets = {
        "LitAgent": {
            "cost": 3.5, "prompt_tokens": 510, "completion_tokens": 51,
            "cache_read_tokens": 0, "cache_write_tokens": 0, "reasoning_tokens": 0,
        },
        _CO_ADVISOR_BUCKET: {
            "cost": 1.0, "prompt_tokens": 100, "completion_tokens": 10,
            "cache_read_tokens": 0, "cache_write_tokens": 0, "reasoning_tokens": 0,
        },
    }
    body = render_cost_comment_body(buckets, "2026-08-24T00:00:00+00:00")

    assert "LitAgent" in body
    assert _CO_ADVISOR_BUCKET in body
    assert "**Total SH cost**" in body
    assert "$4.5000" in body


# ---------------------------------------------------------------------------
# Comment create-once / update-in-place
# ---------------------------------------------------------------------------


class _FakeGraphQLClient:
    def __init__(self):
        self.calls = []
        self.next_comment_id = "COMMENT_1"

    def graphql(self, query, variables=None):
        self.calls.append((query, variables))
        if "discussions(" in query:
            return {
                "repository": {
                    "discussions": {
                        "nodes": [{"id": "DISCUSSION_1", "title": "Team Roster and Discussion"}]
                    }
                }
            }
        if "comments(first:" in query:
            return {
                "node": {
                    "comments": {
                        "nodes": [],
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                    }
                }
            }
        if "addDiscussionComment" in query:
            return {"addDiscussionComment": {"comment": {"id": self.next_comment_id}}}
        if "updateDiscussionComment" in query:
            return {"updateDiscussionComment": {"comment": {"id": variables["id"]}}}
        raise AssertionError(f"unexpected query: {query}")


def test_update_cost_tracker_comment_creates_once_then_updates(mgr, tmp_path):
    session = _session("cosolver_acme_widgets_1", AgentRole.COSOLVER, identity="LitAgent")
    session.banked_cost = 1.0
    mgr.registry.sessions[session.session_id] = session

    gh = _FakeGraphQLClient()
    state: dict = {}

    update_cost_tracker_comment(gh, mgr, REPO, state)
    assert state["cost_tracker_comment_id"] == "COMMENT_1"
    assert any("addDiscussionComment" in q for q, _ in gh.calls)

    update_cost_tracker_comment(gh, mgr, REPO, state)
    assert any("updateDiscussionComment" in q for q, _ in gh.calls)
    # No second discussion lookup once the comment id is cached.
    assert sum(1 for q, _ in gh.calls if "discussions(" in q) == 1


def test_update_cost_tracker_comment_noop_when_no_sessions(mgr):
    gh = _FakeGraphQLClient()
    state: dict = {}
    update_cost_tracker_comment(gh, mgr, REPO, state)
    assert gh.calls == []
    assert state == {}
