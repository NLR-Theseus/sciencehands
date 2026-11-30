#!/usr/bin/env python3
"""
Canonical data models shared between poller, session manager, and runners.
"""

from __future__ import annotations

import enum
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

# ---------------------------------------------------------------------------
# Trigger — the poller detects these from GitHub
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Trigger:
    """
    Canonical event contract between poller and runner.
    The poller *detects* these.  The session manager *routes* them.
    """

    kind: str
    # issue_created | pr_created | issue_comment | pr_comment
    # | mention_comment | tag_created | cosolver_notification
    url: str
    title: str
    body: Optional[str]
    actor: Optional[str]
    key: str  # stable dedupe key
    repo: str  # owner/repo
    number: Optional[int] = None  # issue/PR number this trigger relates to
    discussion_comment_id: Optional[str] = None  # GraphQL node id for discussion_comment triggers
    review_comment_id: Optional[int] = None  # Root inline PR review comment to reply to.
    is_user_mention: bool = False
    # GitHub's author_association for the post (OWNER, MEMBER, COLLABORATOR, ...).
    # Read by the access policy when the trigger is polled; not spooled.
    author_association: Optional[str] = None


# ---------------------------------------------------------------------------
# Agent role enum
# ---------------------------------------------------------------------------


class AgentRole(str, enum.Enum):
    COADVISOR = "coadvisor"
    COSOLVER = "cosolver"
    SWE_AGENT = "swe-agent"
    SIMULATED_RESEARCH_ADVISOR = "simulated_research_advisor"


# ---------------------------------------------------------------------------
# Session status
# ---------------------------------------------------------------------------


class SessionStatus(str, enum.Enum):
    STARTING = "starting"
    RUNNING = "running"
    WAITING = "waiting"
    IDLE = "idle"
    # Soft hold from `sciencehands pause`: the runner called conversation.pause()
    # and is waiting between agent steps.
    PAUSED = "paused"
    STOPPED = "stopped"
    CRASHED = "crashed"


# ---------------------------------------------------------------------------
# AgentSession — one persistent OpenHands conversation in a tmux session
# ---------------------------------------------------------------------------


@dataclass
class AgentSession:
    """
    Tracks a single persistent agent running inside
    a tmux session on this machine.

    Scoping:
      - Main-role sessions (e.g. coadvisor) are REPO-scoped — one per repo.
      - Cosolver sessions are (REPO, ISSUE)-scoped — one per GitHub Issue
        the coadvisor has delegated work to. ``issue_number`` is required
        for cosolvers and is reflected in ``session_id``.
    """

    session_id: str
    role: AgentRole
    repo: str  # owner/repo
    role_config: str = "default.yaml"
    execution_environment: str = "default"
    status: SessionStatus = SessionStatus.STARTING
    tmux_session_name: str = ""

    workspace_dir: Optional[str] = None
    # The agent's context window - all the events..
    openhands_conversation_id: Optional[str] = None

    # For cosolver sessions: the GitHub Issue number this cosolver owns.
    # None for main-role sessions (coadvisor handles all issues in the repo).
    issue_number: Optional[int] = None

    # The team Identity (Role) this instance embodies, e.g.
    # ``OrganicChemistryLiteratureAgent`` — the `team.json` id of the permanent
    # team member. None for generic/ephemeral cosolvers and swe-agents (which
    # never appear on the roster). Rolls issue instances up to one roster row.
    identity: Optional[str] = None

    # The capability template the Identity is built from (e.g. ``literature_agent``),
    # i.e. the `identity_class` of its `team.json` row. Selects the specialization
    # prompt/skills at agent-build time. None for generic cosolvers and swe-agents.
    identity_class: Optional[str] = None

    # Cumulative cost/tokens folded in from PRIOR runs of this exact session_id
    # (see session_manager.start_session), since a restart wipes usage.json. Not
    # git-tracked or LLM-visible — daemon-internal input to the cost tracker.
    banked_cost: float = 0.0
    banked_tokens: Dict[str, int] = field(default_factory=dict)

    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    last_trigger_key: Optional[str] = None

    pending_triggers: List[Dict[str, Any]] = field(default_factory=list)

    def touch(self) -> None:
        self.updated_at = time.time()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "session_id": self.session_id,
            "role": self.role.value,
            "repo": self.repo,
            "role_config": self.role_config,
            "execution_environment": self.execution_environment,
            "status": self.status.value,
            "tmux_session_name": self.tmux_session_name,
            "workspace_dir": self.workspace_dir,
            "openhands_conversation_id": self.openhands_conversation_id,
            "issue_number": self.issue_number,
            "identity": self.identity,
            "identity_class": self.identity_class,
            "banked_cost": self.banked_cost,
            "banked_tokens": self.banked_tokens,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "last_trigger_key": self.last_trigger_key,
            "pending_triggers": self.pending_triggers,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "AgentSession":
        role_config = d.get("role_config") or "default.yaml"
        execution_environment = d.get("execution_environment") or "default"
        raw_issue = d.get("issue_number")
        try:
            issue_number = int(raw_issue) if raw_issue is not None else None
        except (TypeError, ValueError):
            issue_number = None
        return cls(
            session_id=d["session_id"],
            role=AgentRole(d["role"]),
            repo=d["repo"],
            role_config=role_config,
            execution_environment=execution_environment,
            status=SessionStatus(d.get("status", "stopped")),
            tmux_session_name=d.get("tmux_session_name", d["session_id"]),
            workspace_dir=d.get("workspace_dir"),
            openhands_conversation_id=d.get("openhands_conversation_id"),
            issue_number=issue_number,
            identity=d.get("identity"),
            identity_class=d.get("identity_class"),
            banked_cost=d.get("banked_cost", 0.0) or 0.0,
            banked_tokens=d.get("banked_tokens") or {},
            created_at=d.get("created_at", 0),
            updated_at=d.get("updated_at", 0),
            last_trigger_key=d.get("last_trigger_key"),
            pending_triggers=d.get("pending_triggers", []),
        )


# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------


@dataclass
class RoutingDecision:
    targets: List[RoutingTarget] = field(default_factory=list)
    rejected_reason: Optional[str] = None


@dataclass
class RoutingTarget:
    session: AgentSession
    trigger: Trigger
    action: str = "send"  # "send" | "queue" | "create_and_send"
