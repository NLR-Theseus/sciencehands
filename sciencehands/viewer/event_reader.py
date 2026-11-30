"""Reconstruct agent turns from the persisted OpenHands conversation event store.

Layout this module reads (written by ``base_runner._conversation_persistence``)::

    <run_root>/<session_id>/
        agent_conversations/<conv_hex>/meta.json      # agent + LLM + MCP config
        agent_conversations/<conv_hex>/events/event-NNNNN-<uuid>.json
        usage.json, status.json                       # runner sidecars

Turn boundaries are user ``MessageEvent``s — i.e. exactly the two
``conversation.send_message(...)`` calls in ``base_runner``: the initial
``build_GitHub_trigger_prompt`` output and each ``build_GitHub_IssuePR_message``
followup. Everything is best-effort: a corrupt or half-written event file is
skipped rather than failing the whole session.
"""

from __future__ import annotations

import json
import logging
import os
import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Optional

from sciencehands import paths
from sciencehands.app import conversation_health, conversation_state
from sciencehands.viewer.redact import redact_obj, redact_text

DEFAULT_RUN_ROOT = paths.DEFAULT_RUN_ROOT

# Prefixes stamped by the two prompt builders in base_runner.
INITIAL_PROMPT_PREFIX = "## Current Trigger"
FOLLOWUP_PROMPT_PREFIX = "New event: **"

TURN_INITIAL = "initial_trigger"
TURN_FOLLOWUP = "followup"
TURN_OTHER = "other"

_SECTION_RE = re.compile(r"^## (.+)$", re.M)
_FOLLOWUP_KIND_RE = re.compile(r"^New event: \*\*(.+?)\*\*")
logger = logging.getLogger(__name__)


@dataclass
class Activity:
    kind: str
    timestamp: str
    label: str
    content: str
    tool_call_id: str = ""
    llm_response_id: str = ""
    llm_log_id: str = ""

    def to_dict(self) -> dict[str, str]:
        return self.__dict__.copy()


@dataclass
class Turn:
    index: int
    kind: str
    timestamp: str
    prompt: str
    trigger: dict[str, str]
    responses: list[str] = field(default_factory=list)
    timeline: list[Activity] = field(default_factory=list)
    action_count: int = 0
    observation_count: int = 0
    other_event_count: int = 0

    @property
    def char_count(self) -> int:
        return len(self.prompt)

    @property
    def approx_tokens(self) -> int:
        return len(self.prompt) // 4

    @property
    def sections(self) -> list[str]:
        return _SECTION_RE.findall(self.prompt)

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "kind": self.kind,
            "timestamp": self.timestamp,
            "prompt": self.prompt,
            "trigger": self.trigger,
            "responses": self.responses,
            "timeline": [entry.to_dict() for entry in self.timeline],
            "action_count": self.action_count,
            "observation_count": self.observation_count,
            "other_event_count": self.other_event_count,
            "char_count": self.char_count,
            "approx_tokens": self.approx_tokens,
            "sections": self.sections,
        }


@dataclass
class SessionSummary:
    session_id: str
    role: str
    conv_dir: Optional[Path]
    task: str = ""
    repo: str = ""
    issue_number: Optional[int] = None
    identity: Optional[str] = None
    identity_class: Optional[str] = None
    model: str = ""
    status: str = ""
    status_detail: str = ""
    conversation_note: str = ""
    execution_status: str = "unknown"
    execution_detail: str = ""
    execution_label: str = "Unknown"
    previous_conversation_failure: str = ""
    cost: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    turn_count: int = 0
    last_activity: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        d = self.__dict__.copy()
        d["conv_dir"] = str(self.conv_dir) if self.conv_dir else None
        return d


@dataclass
class SessionDetail:
    summary: SessionSummary
    system_prompt: str
    agent_config: dict[str, Any]
    turns: list[Turn]

    def to_dict(self) -> dict[str, Any]:
        return {
            "summary": self.summary.to_dict(),
            "system_prompt": self.system_prompt,
            "agent_config": self.agent_config,
            "turns": [t.to_dict() for t in self.turns],
        }


# ---------------------------------------------------------------------------
# Event store access
# ---------------------------------------------------------------------------


def _read_json(path: Path) -> Optional[Any]:
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def iter_events(conv_dir: Path) -> Iterator[dict[str, Any]]:
    """Yield event dicts in write order; unreadable files are skipped."""
    yield from conversation_health.iter_events(conv_dir)


def load_llm_inputs(
    conv_dir: Path, *, response_id: str = "", log_id: str = ""
) -> Optional[dict[str, Any]]:
    """Load a captured SDK log by exact response or log-event ID, never by time."""
    if bool(response_id) == bool(log_id):
        raise ValueError("Supply exactly one response ID or log-event ID.")
    for event in iter_events(conv_dir):
        if event.get("kind") != "LLMCompletionLogEvent":
            continue
        if log_id and event.get("id") != log_id:
            continue
        try:
            data = json.loads(event.get("log_data") or "")
            if not isinstance(data, dict):
                raise ValueError("Completion log must be an object.")
            if not isinstance(data.get("messages"), list) and not isinstance(data.get("input"), list):
                raise ValueError("Completion log has no captured messages or input.")
        except (TypeError, ValueError):
            logger.warning("Malformed LLM completion log event %s", event.get("id"))
            if log_id:
                raise ValueError("Captured LLM log is malformed.") from None
            continue
        response = data.get("response")
        if response_id and (
            not isinstance(response, dict) or response.get("id") != response_id
        ):
            continue
        return redact_obj({
            "model": event.get("model_name", ""),
            "usage_id": event.get("usage_id", ""),
            "log": data,
        })
    return None


def _message_text(event: dict[str, Any]) -> str:
    content = (event.get("llm_message") or {}).get("content") or []
    parts = [
        c.get("text", "")
        for c in content
        if isinstance(c, dict) and c.get("type") == "text"
    ]
    return "\n".join(p for p in parts if p)


def _classify(prompt: str) -> str:
    if prompt.startswith(INITIAL_PROMPT_PREFIX):
        return TURN_INITIAL
    if prompt.startswith(FOLLOWUP_PROMPT_PREFIX):
        return TURN_FOLLOWUP
    return TURN_OTHER


def parse_trigger_metadata(prompt: str, kind: str) -> dict[str, str]:
    """Pull the header fields the prompt builders emit (Kind/Repo/Issue/Actor/URL)."""
    meta: dict[str, str] = {}
    if kind == TURN_FOLLOWUP:
        m = _FOLLOWUP_KIND_RE.match(prompt)
        if m:
            meta["kind"] = m.group(1)
    # Header fields live in the first block, before the first blank-line-separated body.
    for line in prompt.split("\n")[:12]:
        for label, key in (
            ("Kind: ", "kind"),
            ("Repo: ", "repo"),
            ("Issue: ", "number"),
            ("Issue/PR: ", "number"),
            ("Discussion: ", "number"),
            ("Actor: ", "actor"),
            ("From: ", "actor"),
            ("URL: ", "url"),
        ):
            if line.startswith(label) and key not in meta:
                meta[key] = line[len(label) :].strip()
    return meta


def load_turns(conv_dir: Path) -> list[Turn]:
    turns: list[Turn] = []
    current: Optional[Turn] = None
    for event in iter_events(conv_dir):
        event_kind = event.get("kind")
        source = event.get("source")
        if event_kind == "MessageEvent" and source == "user":
            prompt = redact_text(_message_text(event))
            turn_kind = _classify(prompt)
            current = Turn(
                index=len(turns),
                kind=turn_kind,
                timestamp=str(event.get("timestamp", "")),
                prompt=prompt,
                trigger=parse_trigger_metadata(prompt, turn_kind),
            )
            turns.append(current)
        elif current is None:
            continue
        elif event_kind == "LLMCompletionLogEvent":
            current.timeline.append(Activity(
                "llm_request", str(event.get("timestamp", "")),
                f"{event.get('usage_id', 'default')}: {event.get('model_name', '')}",
                "", llm_log_id=str(event.get("id") or ""),
            ))
        elif event_kind == "MessageEvent" and source == "agent":
            text = redact_text(_message_text(event)).strip()
            if text:
                current.responses.append(text)
            reasoning = (event.get("llm_message") or {}).get("reasoning_content")
            content = text + (f"\nReasoning: {redact_text(reasoning)}" if isinstance(reasoning, str) and reasoning else "")
            if content:
                current.timeline.append(Activity(
                    "message", str(event.get("timestamp", "")), "Agent message",
                    content, llm_response_id=str(event.get("llm_response_id") or ""),
                ))
        elif event_kind == "ActionEvent":
            current.action_count += 1
            payload = {
                key: event[key] for key in (
                    "summary", "thought", "reasoning_content", "action", "tool_call"
                ) if event.get(key) is not None
            }
            current.timeline.append(Activity(
                "action", str(event.get("timestamp", "")),
                str(event.get("tool_name") or "Action"),
                json.dumps(redact_obj(payload), indent=2, default=str),
                str(event.get("tool_call_id") or ""),
                llm_response_id=str(event.get("llm_response_id") or ""),
            ))
        elif event_kind == "ObservationEvent":
            current.observation_count += 1
            current.timeline.append(Activity(
                "observation", str(event.get("timestamp", "")),
                str(event.get("tool_name") or "Observation"),
                json.dumps(redact_obj(event.get("observation")), indent=2, default=str),
                str(event.get("tool_call_id") or ""),
            ))
        elif event_kind == "AgentErrorEvent":
            # A tool call the SDK rejected (e.g. arguments that failed validation).
            # It stands in for the observation, so without it the call looks like it
            # went nowhere.
            current.timeline.append(Activity(
                "error", str(event.get("timestamp", "")),
                str(event.get("tool_name") or "Error"),
                json.dumps(redact_obj({"error": event.get("error")}), indent=2, default=str),
                str(event.get("tool_call_id") or ""),
            ))
        else:
            current.other_event_count += 1
    return turns


def load_system_prompt(conv_dir: Path) -> str:
    for event in iter_events(conv_dir):
        if event.get("kind") == "SystemPromptEvent":
            return redact_text((event.get("system_prompt") or {}).get("text", ""))
    return ""


def load_agent_config(conv_dir: Path) -> dict[str, Any]:
    meta = _read_json(conv_dir / "meta.json")
    if not isinstance(meta, dict):
        return {}
    return redact_obj(meta)


def _newest_conv_dir(session_dir: Path) -> tuple[Optional[Path], bool]:
    """Select the active conversation, or a labeled archive while reset is pending."""
    root = session_dir / "agent_conversations"
    if not root.is_dir():
        return None, False
    state = conversation_state.read_state(root)
    if state:
        active_id = uuid.uuid5(
            uuid.NAMESPACE_URL,
            conversation_state.conversation_key(
                session_dir.name, conversation_state.current_epoch(state)
            ),
        ).hex
        active = root / active_id
        if (active / "events").is_dir():
            return active, False
    candidates = [p for p in root.iterdir() if p.is_dir() and (p / "events").is_dir()]
    if not candidates:
        return None, False
    return max(candidates, key=lambda p: (p / "events").stat().st_mtime), bool(state)


# ---------------------------------------------------------------------------
# Session discovery
# ---------------------------------------------------------------------------


def _role_from_session_id(session_id: str) -> str:
    # Swe sessions use "swe" in the id, while their registered role is "swe-agent".
    if session_id.startswith("sh_swe_"):
        return "swe-agent"
    if session_id.startswith("sh_simulated_research_advisor_"):
        return "simulated_research_advisor"
    parts = session_id.split("_")
    if len(parts) >= 2 and parts[0] == "sh":
        return parts[1]
    return "unknown"


def _load_registry(registry_path: Path) -> dict[str, dict[str, Any]]:
    data = _read_json(registry_path)
    if not isinstance(data, dict):
        return {}
    sessions = data.get("sessions")
    return sessions if isinstance(sessions, dict) else {}


def discover_sessions(
    run_root: str | os.PathLike[str] | None = None,
    registry_path: str | os.PathLike[str] | None = None,
) -> list[SessionSummary]:
    """Scan the run root for sessions with a persisted conversation.

    The session registry is optional enrichment only — ephemeral swe-agent
    sessions are reaped from it but keep their event store on disk.
    """
    root = Path(os.path.expanduser(str(run_root))) if run_root is not None else paths.run_root()
    if registry_path is not None:
        registry = _load_registry(Path(os.path.expanduser(str(registry_path))))
    else:
        # Every repo's registry plus the old shared one (rows not yet migrated).
        registry = {}
        for registry_file in paths.session_registry_paths(root):
            registry.update(_load_registry(registry_file))
    summaries: list[SessionSummary] = []
    if not root.is_dir():
        return summaries

    for session_dir in sorted(root.iterdir()):
        if not session_dir.is_dir():
            continue
        conv_dir, archived = _newest_conv_dir(session_dir)
        if conv_dir is None:
            continue
        session_id = session_dir.name
        reg = registry.get(session_id) or {}
        summary = SessionSummary(
            session_id=session_id,
            role=str(reg.get("role") or _role_from_session_id(session_id)),
            conv_dir=conv_dir,
            repo=str(reg.get("repo") or ""),
            issue_number=reg.get("issue_number"),
            identity=reg.get("identity"),
            identity_class=reg.get("identity_class"),
            status=str(reg.get("status") or ""),
            conversation_note=(
                "Archived conversation (reset pending)" if archived else "Current conversation"
            ),
        )
        health = conversation_health.read_health(conv_dir)
        summary.execution_status = redact_text(health.execution_status)
        summary.execution_detail = redact_text(health.detail)
        summary.execution_label = redact_text(health.label)
        if (
            not archived
            and health.execution_status not in {"error", "stuck"}
            and not (health.observed_steps or health.agent_responses)
        ):
            previous = conversation_health.previous_failure(session_dir)
            if previous is not None:
                conv_id, previous_health = previous
                summary.previous_conversation_failure = redact_text(
                    f"{conv_id}: {previous_health.label}"
                )

        meta = _read_json(conv_dir / "meta.json")
        if isinstance(meta, dict):
            summary.model = str(
                ((meta.get("agent") or {}).get("llm") or {}).get("model") or ""
            )

        status = _read_json(session_dir / "status.json")
        if isinstance(status, dict):
            runner_status = str(status.get("status", ""))
            if summary.status not in ("stopped", "crashed"):
                summary.status = runner_status
            if runner_status == summary.status:
                summary.status_detail = redact_text(str(status.get("detail", "")))

        usage = _read_json(session_dir / "usage.json")
        combined = usage.get("combined") or {} if isinstance(usage, dict) else {}
        banked = reg.get("banked_tokens") or {}
        banked_cost = float(reg.get("banked_cost") or 0.0)
        live_cost = float(combined.get("cost", 0.0) or 0.0)
        token_fields = (
            "prompt_tokens", "completion_tokens", "cache_read_tokens",
            "cache_write_tokens", "reasoning_tokens",
        )
        live_tokens = {key: int(combined.get(key, 0) or 0) for key in token_fields}
        banked_tokens = {key: int(banked.get(key, 0) or 0) for key in token_fields}
        live_covers_banked = (
            os.getenv("SCIENCEHANDS_PERSIST_CONVERSATIONS", "1") != "0"
            and live_cost >= banked_cost
            and all(live_tokens[key] >= banked_tokens[key] for key in token_fields)
        )
        summary.cost = live_cost if live_covers_banked else banked_cost + live_cost
        summary.prompt_tokens = live_tokens["prompt_tokens"] + (
            0 if live_covers_banked else banked_tokens["prompt_tokens"]
        )
        summary.completion_tokens = live_tokens["completion_tokens"] + (
            0 if live_covers_banked else banked_tokens["completion_tokens"]
        )

        events_dir = conv_dir / "events"
        try:
            summary.last_activity = events_dir.stat().st_mtime
        except OSError:
            summary.last_activity = 0.0
        for event in iter_events(conv_dir):
            if event.get("kind") != "MessageEvent" or event.get("source") != "user":
                continue
            summary.turn_count += 1
            if not summary.repo:
                prompt = _message_text(event)
                if _classify(prompt) == TURN_INITIAL:
                    summary.repo = parse_trigger_metadata(prompt, TURN_INITIAL).get("repo", "")
        summaries.append(summary)

    summaries.sort(key=lambda s: s.session_id)
    return summaries


def discover_archive_sessions(archive_root: str | os.PathLike[str]) -> list[SessionSummary]:
    """Discover task-scoped agent sessions in a benchmark results directory."""
    root = Path(os.path.expanduser(str(archive_root)))
    if not root.is_dir():
        return []
    summaries: list[SessionSummary] = []
    for task_dir in sorted(root.iterdir()):
        if not task_dir.is_dir() or task_dir.is_symlink():
            continue
        result = _read_json(task_dir / "result.json")
        if not isinstance(result, dict):
            continue
        task_sessions = discover_sessions(
            task_dir / "agent_sessions", task_dir / ".missing_registry"
        )
        for summary in task_sessions:
            summary.task = task_dir.name
            summary.session_id = f"{task_dir.name}:{summary.session_id}"
            summary.repo = summary.repo or str(result.get("repo") or "")
            summary.status = summary.status or str(result.get("status") or "")
            if summary.conversation_note == "Current conversation":
                summary.conversation_note = "Archived conversation"
        if not task_sessions:
            task_sessions.append(SessionSummary(
                session_id=f"{task_dir.name}:(unavailable)", task=task_dir.name,
                role="-", conv_dir=None, repo=str(result.get("repo") or ""),
                status=str(result.get("status") or ""),
                conversation_note="Agent events unavailable",
                last_activity=(task_dir / "result.json").stat().st_mtime,
            ))
        summaries.extend(task_sessions)
    summaries.sort(key=lambda summary: summary.session_id)
    return summaries


def load_session_detail(summary: SessionSummary) -> SessionDetail:
    conv_dir = summary.conv_dir
    if conv_dir is None:
        return SessionDetail(summary=summary, system_prompt="", agent_config={}, turns=[])
    return SessionDetail(
        summary=summary,
        system_prompt=load_system_prompt(conv_dir),
        agent_config=load_agent_config(conv_dir),
        turns=load_turns(conv_dir),
    )
