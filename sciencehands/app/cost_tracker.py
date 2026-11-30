"""Deterministic, LLM-free cost-tracker comment on the pinned Team Roster Discussion.

Aggregates cumulative cost per team Identity (Co-Advisor's bucket also absorbs
swe-agent spend, since it delegates them) from AgentSession records — including
STOPPED/CRASHED ones, since SessionRegistry never purges them — so an Identity's
cost is summed across every Issue/session it has ever worked, not just its live
one. Not stored in team.json/TEAM.md (no git tracking): the numbers are computed
here and pushed straight to a single dedicated GitHub Discussion comment that is
edited in place, entirely outside the coadvisor's LLM loop, so this data can
never be hallucinated or drift out of sync with what actually ran.

Currently called from sciencehands.app.heartbeat on the coadvisor's own heartbeat cadence
(see update_cost_tracker_comment) — not a separate poll interval.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
import os
from pathlib import Path
from typing import Any, Dict, Optional

from sciencehands.app.data_models import AgentRole, AgentSession
from sciencehands.app.session_manager import BANKABLE_TOKEN_FIELDS, SessionManager

# Duplicated from app.TEAM_DISCUSSION_TITLE rather than imported, to avoid an
# app -> heartbeat -> cost_tracker -> app import cycle.
_TEAM_DISCUSSION_TITLE = "Team Roster and Discussion"

_CO_ADVISOR_BUCKET = "Co-Advisor"
_GENERIC_COSOLVER_BUCKET = "Other cosolvers"

# Daemon state key caching the dedicated comment's GraphQL node id (create once,
# then edit in place). Lives alongside team_discussion_id/team_discussion_number
# in the same state.json app.py already persists.
_STATE_COMMENT_ID_KEY = "cost_tracker_comment_id"

# Marker prefix identifying our comment's body, so a stale/cleared state.json
# (e.g. after --clear-sessions) doesn't spawn a duplicate: the discussion is
# searched for a comment already starting with this before creating a new one.
_COMMENT_MARKER = "### \U0001f4b0 ScienceHands cost tracker"


def _empty_totals() -> Dict[str, Any]:
    totals: Dict[str, Any] = {k: 0 for k in BANKABLE_TOKEN_FIELDS}
    totals["cost"] = 0.0
    return totals


def _add_into(bucket: Dict[str, Any], totals: Dict[str, Any]) -> None:
    for k in BANKABLE_TOKEN_FIELDS:
        bucket[k] += totals.get(k, 0)
    bucket["cost"] += totals.get("cost", 0.0)


def _read_live_usage(workspace_dir: Optional[str]) -> Dict[str, Any]:
    """The current (in-progress-run) usage.json 'combined' totals for a session,
    or all-zero if the workspace/file is absent or unreadable. Best-effort —
    never raises, since a bad/partial snapshot must not break cost aggregation.
    """
    empty = _empty_totals()
    if not workspace_dir:
        return empty
    usage_file = Path(workspace_dir) / "usage.json"
    if not usage_file.exists():
        return empty
    try:
        snap = json.loads(usage_file.read_text())
    except (json.JSONDecodeError, OSError):
        return empty
    combined = snap.get("combined") or {}
    out = {k: combined.get(k, 0) for k in BANKABLE_TOKEN_FIELDS}
    out["cost"] = combined.get("cost", 0.0) or 0.0
    return out


def _session_total(session: AgentSession) -> Dict[str, Any]:
    """A session's all-time total: cost/tokens banked from prior runs of this
    exact session_id, plus whatever its current usage.json snapshot shows.
    """
    live = _read_live_usage(session.workspace_dir)
    banked = session.banked_tokens or {}
    banked_cost = session.banked_cost or 0.0

    # Default/fallback behavior: keep durable banked totals plus current snapshot.
    summed = {k: banked.get(k, 0) + live.get(k, 0) for k in BANKABLE_TOKEN_FIELDS}
    summed["cost"] = banked_cost + live.get("cost", 0.0)

    # When conversation persistence is on, a resumed run's live snapshot can
    # already be cumulative across restarts. If live is >= banked on every
    # tracked field, prefer live to avoid double counting the pre-restart spend.
    persistence_on = os.environ.get("SCIENCEHANDS_PERSIST_CONVERSATIONS", "1") != "0"
    if persistence_on:
        live_covers_banked = live.get("cost", 0.0) >= banked_cost and all(
            live.get(k, 0) >= banked.get(k, 0) for k in BANKABLE_TOKEN_FIELDS
        )
        if live_covers_banked:
            return live.copy()

    return summed


def _bucket_name(session: AgentSession) -> str:
    if session.role == AgentRole.COSOLVER:
        return session.identity or _GENERIC_COSOLVER_BUCKET
    # COADVISOR and SWE_AGENT (ephemeral, never on the roster) share one bucket:
    # the coadvisor is the one that delegates swe-agent work.
    return _CO_ADVISOR_BUCKET


def aggregate_identity_costs(
    session_mgr: SessionManager, repo: str
) -> Dict[str, Dict[str, Any]]:
    """Group every AgentSession (active AND stopped/crashed) for ``repo`` into
    cost buckets keyed by team Identity, plus the "Co-Advisor" and "Other
    cosolvers" catch-alls. Returns {bucket_name: totals}; each totals dict has
    ``cost`` and the BANKABLE_TOKEN_FIELDS keys.
    """
    buckets: Dict[str, Dict[str, Any]] = {}
    for session in session_mgr.registry.sessions.values():
        if session.repo != repo:
            continue
        name = _bucket_name(session)
        _add_into(buckets.setdefault(name, _empty_totals()), _session_total(session))
    return buckets


def render_cost_comment_body(
    buckets: Dict[str, Dict[str, Any]], updated_at_iso: str
) -> str:
    """Markdown table of cumulative cost per bucket, with a Total SH cost row."""
    lines = [
        "### \U0001f4b0 ScienceHands cost tracker",
        "",
        "| Team member | Cost | Prompt | Completion | Cache read | Cache write | Reasoning |",
        "|---|---|---|---|---|---|---|",
    ]
    total = _empty_totals()
    # Co-Advisor first, named Identities next (alphabetical), generic bucket last.
    ordered = sorted(
        buckets, key=lambda n: (n != _CO_ADVISOR_BUCKET, n == _GENERIC_COSOLVER_BUCKET, n)
    )
    for name in ordered:
        b = buckets[name]
        _add_into(total, b)
        lines.append(
            f"| {name} | ${b['cost']:.4f} | {b['prompt_tokens']:,} | "
            f"{b['completion_tokens']:,} | {b['cache_read_tokens']:,} | "
            f"{b['cache_write_tokens']:,} | {b['reasoning_tokens']:,} |"
        )
    lines.append(
        f"| **Total SH cost** | **${total['cost']:.4f}** | {total['prompt_tokens']:,} | "
        f"{total['completion_tokens']:,} | {total['cache_read_tokens']:,} | "
        f"{total['cache_write_tokens']:,} | {total['reasoning_tokens']:,} |"
    )
    lines.append("")
    lines.append(
        f"_Last updated {updated_at_iso} on the coadvisor's heartbeat cadence "
        "— computed by the daemon, not the LLM._"
    )
    return "\n".join(lines)


def _find_team_discussion_id(gh: Any, repo: str) -> Optional[str]:
    """Look up the pinned team discussion's GraphQL node id by title. Not cached
    here (app.py caches its own copy for other pollers) — this runs once per
    cost-tracker comment creation, not per heartbeat.
    """
    owner, name = repo.split("/", 1)
    query = """
    query($owner: String!, $repo: String!) {
      repository(owner: $owner, name: $repo) {
        discussions(first: 50, orderBy: {field: UPDATED_AT, direction: DESC}) {
          nodes { id title }
        }
      }
    }
    """
    data = gh.graphql(query, {"owner": owner, "repo": name})
    nodes = (data or {}).get("repository", {}).get("discussions", {}).get("nodes", [])
    for node in nodes:
        if node.get("title") == _TEAM_DISCUSSION_TITLE:
            return node["id"]
    return None


def _find_existing_comment_id(gh: Any, discussion_id: str) -> Optional[str]:
    """Search the discussion's existing comments for one already starting with
    _COMMENT_MARKER, so a cleared state.json doesn't spawn a duplicate. Paginates
    since the cost comment could be far down a long-running discussion.
    """
    query = """
    query($id: ID!, $after: String) {
      node(id: $id) {
        ... on Discussion {
          comments(first: 100, after: $after) {
            nodes { id body }
            pageInfo { hasNextPage endCursor }
          }
        }
      }
    }
    """
    after = None
    while True:
        data = gh.graphql(query, {"id": discussion_id, "after": after})
        comments = (data or {}).get("node", {}).get("comments", {})
        for node in comments.get("nodes", []):
            if (node.get("body") or "").startswith(_COMMENT_MARKER):
                return node["id"]
        page_info = comments.get("pageInfo", {})
        if not page_info.get("hasNextPage"):
            return None
        after = page_info.get("endCursor")


def _create_comment(gh: Any, discussion_id: str, body: str) -> str:
    data = gh.graphql(
        """
        mutation($id: ID!, $body: String!) {
          addDiscussionComment(input: { discussionId: $id, body: $body }) {
            comment { id }
          }
        }
        """,
        {"id": discussion_id, "body": body},
    )
    return data["addDiscussionComment"]["comment"]["id"]


def _update_comment(gh: Any, comment_id: str, body: str) -> None:
    gh.graphql(
        """
        mutation($id: ID!, $body: String!) {
          updateDiscussionComment(input: { commentId: $id, body: $body }) {
            comment { id }
          }
        }
        """,
        {"id": comment_id, "body": body},
    )


def update_cost_tracker_comment(
    gh: Any, session_mgr: SessionManager, repo: str, state: Dict[str, Any]
) -> None:
    """Recompute cost buckets and push the cost-tracker comment (create once,
    then edit in place). 
    Never raises: a failure here must not break the heartbeat/poll loop.
    """
    try:
        buckets = aggregate_identity_costs(session_mgr, repo)
        if not buckets: 
            # if there are no agent sessions
            raise RuntimeError("No agent sessions found")
        updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        body = render_cost_comment_body(buckets, updated_at)

        comment_id = state.get(_STATE_COMMENT_ID_KEY)
        # no comment stored in the state, either it doesn't exist
        # or the state is new (no comment id cached)
        if not comment_id:
            discussion_id = _find_team_discussion_id(gh, repo)
            if not discussion_id:
                raise RuntimeError("Failed to find team discussion ID")
            comment_id = _find_existing_comment_id(gh, discussion_id)
            if comment_id:
                _update_comment(gh, comment_id, body)
            else:
                comment_id = _create_comment(gh, discussion_id, body)
            state[_STATE_COMMENT_ID_KEY] = comment_id
            return

        try:
            _update_comment(gh, comment_id, body)
        except Exception:
            # The cached comment id may be stale (comment/thread deleted) —
            # drop it so the next heartbeat recreates it instead of failing forever.
            state.pop(_STATE_COMMENT_ID_KEY, None)
    except Exception as e:
        print(f"[cost tracker] update failed: {e!r}")
