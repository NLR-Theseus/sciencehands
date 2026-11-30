"""Observed execution outcomes, scoped to a persisted conversation."""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from sciencehands.app import conversation_state

logger = logging.getLogger(__name__)
OUTCOME_FILENAME = "runner-outcome.json"


def write_json(path: Path, payload: dict[str, Any]) -> None:
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(payload))
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def iter_events(conv_dir: Path) -> Iterator[dict[str, Any]]:
    for path in sorted((conv_dir / "events").glob("event-*.json")):
        try:
            event = json.loads(path.read_text())
        except (OSError, ValueError) as exc:
            logger.warning("Cannot read conversation event %s: %s", path, exc)
            continue
        if isinstance(event, dict):
            yield event
        else:
            logger.warning("Invalid conversation event object: %s", path)


def active_conversation_dir(workspace: Path) -> Path | None:
    root = workspace / conversation_state.CONVERSATIONS_DIRNAME
    state = conversation_state.read_state(root)
    key = conversation_state.conversation_key(
        workspace.name, conversation_state.current_epoch(state)
    )
    active = root / uuid.uuid5(uuid.NAMESPACE_URL, key).hex
    return active if active.is_dir() else None


def previous_failure(workspace: Path) -> tuple[str, ConversationHealth] | None:
    root = workspace / conversation_state.CONVERSATIONS_DIRNAME
    epoch = conversation_state.current_epoch(conversation_state.read_state(root))
    for previous_epoch in range(epoch - 1, -1, -1):
        key = conversation_state.conversation_key(workspace.name, previous_epoch)
        identifier = uuid.uuid5(uuid.NAMESPACE_URL, key).hex
        conv_dir = root / identifier
        if not conv_dir.is_dir():
            continue
        health = read_health(conv_dir)
        if health.execution_status in {"error", "stuck"}:
            return identifier, health
        if health.execution_status == "finished" and (
            health.observed_steps or health.agent_responses
        ):
            break
    return None


@dataclass(frozen=True)
class ConversationHealth:
    execution_status: str = "unknown"
    detail: str = ""
    event_id: str = ""
    observed_steps: int = 0
    agent_responses: int = 0
    user_event_id: str = ""

    @property
    def label(self) -> str:
        label = self.execution_status
        if label not in {"running", "paused"} and not (
            self.observed_steps or self.agent_responses
        ):
            label += " (no observed progress)"
        return label


def read_health(conv_dir: Path) -> ConversationHealth:
    status, detail, event_id = "unknown", "", ""
    steps = responses = 0
    user_event_id = ""
    for event in iter_events(conv_dir):
        kind = event.get("kind")
        if kind == "MessageEvent" and event.get("source") == "user":
            steps = responses = 0
            user_event_id = str(event.get("id") or "")
            if status not in {"error", "stuck"}:
                status = "unknown"
        elif kind == "ActionEvent":
            steps += 1
        elif kind == "MessageEvent" and event.get("source") == "agent":
            content = (event.get("llm_message") or {}).get("content") or []
            if any(part.get("text", "").strip() for part in content if isinstance(part, dict)):
                responses += 1
        elif kind == "ConversationStateUpdateEvent" and event.get("key") == "execution_status":
            status = str(event.get("value") or "unknown").lower()
            event_id = str(event.get("id") or "")
    outcome_path = conv_dir / OUTCOME_FILENAME
    if outcome_path.exists():
        try:
            outcome = json.loads(outcome_path.read_text())
            if not isinstance(outcome, dict):
                raise ValueError("expected an object")
        except (OSError, ValueError) as exc:
            logger.warning("Cannot read conversation outcome %s: %s", outcome_path, exc)
        else:
            # A newly persisted SDK status supersedes an older runner observation.
            if (
                outcome.get("event_id", "") == event_id
                and outcome.get("user_event_id", "") == user_event_id
            ):
                if status not in {"error", "stuck"}:
                    status = str(outcome.get("execution_status") or status)
                detail = str(outcome.get("detail") or "")
    return ConversationHealth(status, detail, event_id, steps, responses, user_event_id)


def record_outcome(conv_dir: Path, health: ConversationHealth) -> None:
    write_json(conv_dir / OUTCOME_FILENAME, {
        "execution_status": health.execution_status,
        "detail": health.detail,
        "event_id": health.event_id,
        "user_event_id": health.user_event_id,
    })
