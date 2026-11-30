#!/usr/bin/env python3
"""
Inter-agent action protocol for ScienceHands.

Agents write JSON action files to their outbox/ directory.
The daemon scans outboxes each cycle and executes the actions.

Actions:
  - launch_cosolver:        Coadvisor requests a cosolver to be spun up with a task
  - launch_swe_agent:       Coadvisor requests an ephemeral swe-agent for a small task
  - message_coadvisor:  Cosolver sends a message to the coadvisor
  - message_cosolver:  Coadvisor sends a message to a cosolver
  - update_status:          Agent declares its own status
  - close_session:          Agent requests its own shutdown
  - schedule_next_heartbeat: Coadvisor sets the delay until the next team heartbeat
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional
import requests

from sciencehands.app.data_models import AgentRole, SessionStatus, Trigger
from sciencehands.app import control, file_state
from sciencehands.app.heartbeat import apply_next_heartbeat, HeartbeatConfig
from sciencehands.app.session_manager import SessionHeld, SessionManager, role_owned_by


class ActionDeferred(RuntimeError):
    """A valid action cannot be delivered yet; keep its outbox file for retry."""


@dataclass
class AgentAction:
    action: str
    session_id: str = ""
    payload: Dict[str, Any] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)
    _outbox_path: Optional[Path] = field(default=None, repr=False, compare=False)
    _repo: Optional[str] = field(default=None, repr=False, compare=False)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "action": self.action,
            "session_id": self.session_id,
            "payload": self.payload,
            "timestamp": self.timestamp,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "AgentAction":
        return cls(
            action=d.get("action", ""),
            session_id=d.get("session_id", ""),
            payload=d.get("payload", {}),
            timestamp=d.get("timestamp", time.time()),
        )


def _timestamp_from_action_filename(action_file: Path) -> float:
    """
    Parse the trailing millisecond epoch out of `action_<ms>.json` filenames
    produced by sciencehands.tools.communication. Falls back to file mtime,
    then to current time. Agents never have to supply this.
    """
    stem = action_file.stem  # e.g. "action_1716840000123"
    _, _, tail = stem.partition("action_")
    if tail.isdigit():
        return int(tail) / 1000.0
    return action_file.stat().st_mtime


def scan_all_outboxes(
    session_mgr: SessionManager, *, repo: Optional[str] = None,
    owner_role: Optional[AgentRole] = None,
) -> List[AgentAction]:
    actions: List[AgentAction] = []
    for session in session_mgr.registry.sessions.values():
        if repo is not None and session.repo != repo:
            continue
        if owner_role is not None and not role_owned_by(session.role, owner_role):
            continue
        if not session.workspace_dir:
            continue
        outbox_dir = Path(session.workspace_dir) / "outbox"
        if not outbox_dir.exists():
            continue
        for action_file in sorted(outbox_dir.glob("action_*.json")):
            try:
                data = json.loads(action_file.read_text())
                if not isinstance(data, dict) or not isinstance(data.get("payload", {}), dict):
                    raise ValueError("Action and payload must be JSON objects")
                # Auto-populate fields the agent never supplies via MCP:
                # session_id is always the iterated session (agents don't
                # assert their own id), timestamp comes from the filename.
                data["session_id"] = session.session_id
                if "timestamp" not in data:
                    data["timestamp"] = _timestamp_from_action_filename(action_file)
                action = AgentAction.from_dict(data)
                action._outbox_path = action_file
                action._repo = session.repo
                actions.append(action)
            except (json.JSONDecodeError, TypeError, ValueError) as e:
                print(f"[outbox] error reading {action_file}: {e}")
                errors_dir = outbox_dir / "errors"
                errors_dir.mkdir(exist_ok=True)
                action_file.rename(errors_dir / action_file.name)
    return actions


def execute_actions(
    actions: List[AgentAction],
    session_mgr: SessionManager,
    runner_script_path: str,
    dry_run: bool,
    state: Optional[Dict[str, Any]] = None,
    heartbeat_cfg: Optional[HeartbeatConfig] = None,
    state_path: Optional[Path] = None,
    work_generation: Optional[int] = None,
) -> None:
    for action in actions:
        source = session_mgr.registry.get_by_id(action.session_id)
        repo = source.repo if source is not None else action._repo
        if repo is None:
            _execute_action(
                action, session_mgr, runner_script_path, dry_run, state,
                heartbeat_cfg, state_path,
            )
            continue

        with control.lifecycle_lock(repo):
            current = control.read_control(repo)
            if work_generation is not None and current.work_generation != work_generation:
                if action._outbox_path and action._outbox_path.exists():
                    retired = action._outbox_path.with_name(
                        f"{action._outbox_path.name}.retired-{current.work_generation}"
                    )
                    action._outbox_path.replace(retired)
                continue
            if source is None:
                continue
            if current.is_held(source.issue_number, session_id=source.session_id):
                continue
            _execute_action(
                action, session_mgr, runner_script_path, dry_run, state,
                heartbeat_cfg, state_path,
            )


def _execute_action(
    action: AgentAction,
    session_mgr: SessionManager,
    runner_script_path: str,
    dry_run: bool,
    state: Optional[Dict[str, Any]],
    heartbeat_cfg: Optional[HeartbeatConfig],
    state_path: Optional[Path],
) -> None:
    delivered = None
    try:
        if action.action == "launch_cosolver":
            delivered = _execute_launch_cosolver(
                action, session_mgr, runner_script_path, dry_run
            )
        elif action.action == "launch_swe_agent":
            delivered = _execute_launch_swe_agent(
                action, session_mgr, runner_script_path, dry_run
            )
        elif action.action == "message_cosolver":
            delivered = _execute_message_cosolver(action, session_mgr)
        elif action.action == "message_coadvisor":
            delivered = _execute_message_coadvisor(action, session_mgr)
        elif action.action == "update_status":
            _execute_update_status(action, session_mgr)
        elif action.action == "close_session":
            _execute_close_session(action, session_mgr)
        elif action.action == "schedule_next_heartbeat":
            _execute_schedule_next_heartbeat(action, state, heartbeat_cfg)
            if state_path is not None:
                from sciencehands.app.app import save_state

                if state is None:
                    raise RuntimeError("Cannot commit heartbeat scheduling without poller state")
                save_state(state_path, state)
        else:
            raise ValueError(f"Unknown action: {action.action}")
        if action._outbox_path and not dry_run:
            processed = action._outbox_path.parent / "processed"
            processed.mkdir(exist_ok=True)
            action._outbox_path.rename(processed / action._outbox_path.name)
    except (ValueError, TypeError, KeyError) as e:
        print(f"[outbox] rejected {action.action}: {e}")
        if action._outbox_path:
            errors = action._outbox_path.parent / "errors"
            errors.mkdir(exist_ok=True)
            action._outbox_path.rename(errors / action._outbox_path.name)
        return
    except Exception as e:
        print(f"[outbox] error executing {action.action}: {e}")
        if action._outbox_path:
            retryable = isinstance(
                e, (
                    ActionDeferred, SessionHeld, OSError, requests.RequestException,
                    TimeoutError, subprocess.SubprocessError,
                )
            )
            if isinstance(e, RuntimeError):
                status = re.search(r"\b(?:HTTP\s*)?(\d{3})\b", str(e))
                retryable = retryable or bool(
                    status and (int(status.group(1)) == 429 or int(status.group(1)) >= 500)
                )
            if retryable:
                return
            errors = action._outbox_path.parent / "errors"
            errors.mkdir(exist_ok=True)
            action._outbox_path.rename(errors / action._outbox_path.name)
            print(f"[outbox] moved failed {action.action} to {errors}")
            return
        source = session_mgr.registry.get_by_id(action.session_id)
        if source and source.workspace_dir:
            path = Path(source.workspace_dir) / "outbox" / f"action_{int(action.timestamp * 1000)}.json"
            file_state.atomic_write(path, action.to_dict())
        else:
            raise RuntimeError(f"Cannot retain failed action {action.action}: source is unavailable") from e
        return
    # After dispatch, not before: only the handler knows who the message
    # actually went to (launch_cosolver can auto-create the issue and start,
    # reuse or queue onto a session). Recorded on BOTH ends so each agent's
    # transcript shows its own conversation.
    try:
        record_for_transcript(action, session_mgr, dry_run, recipients=delivered or [])
    except Exception as e:  # observability must never break the action itself
        print(f"[transcript] skipped {action.action}: {e}")


#: Actions whose payload carries text one agent sent another. Anything else is
#: bookkeeping (status, close, heartbeat) and is not a conversation.
_MESSAGE_ACTIONS = {
    "launch_cosolver": ("coadvisor", "cosolver"),
    "launch_swe_agent": ("coadvisor", "swe-agent"),
    "message_cosolver": ("coadvisor", "cosolver"),
    "message_coadvisor": ("cosolver", "coadvisor"),
}


def _message_text(payload: Dict[str, Any]) -> str:
    """The human-readable request out of a payload, whatever the action called it."""
    for key in ("message", "task", "task_description", "body", "text"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def record_for_transcript(
    action: AgentAction,
    session_mgr: SessionManager,
    dry_run: bool,
    recipients: Optional[List[Any]] = None,
) -> None:
    """Append this action to the sending session's transcript, if it is a message.

    Called for every outbox action from one place, because the dispatch loop is the
    only spot that sees all of them. Best-effort by construction: the caller wraps
    this and an unwritable transcript must never stop work from being delegated.
    """
    if dry_run or action.action not in _MESSAGE_ACTIONS:
        return
    text = _message_text(action.payload or {})
    if not text:
        return
    sender, recipient = _MESSAGE_ACTIONS[action.action]

    from sciencehands.app import transcript as tr

    message = tr.Message(
        sender=sender,
        recipient=recipient,
        kind=action.action,
        body=text,
        timestamp=action.timestamp,
    )
    sender_session = session_mgr.registry.sessions.get(action.session_id)
    seen = set()
    for session in [sender_session, *(recipients or [])]:
        if session is None or not session.repo or session.session_id in seen:
            continue
        seen.add(session.session_id)
        # One failing end must not cost the other its copy.
        try:
            tr.append_message(
                repo=session.repo,
                role=session.role.value,
                session_id=session.session_id,
                message=message,
                parent_issue=session.issue_number,
                workspace=Path(session.workspace_dir) if session.workspace_dir else None,
            )
        except Exception as e:
            print(f"[transcript] {session.session_id}: could not record message ({e})")


def _execute_launch_cosolver(
    action: AgentAction,
    session_mgr: SessionManager,
    runner_script_path: str,
    dry_run: bool,
) -> None:
    """
    Coadvisor requests a cosolver to be launched.

    Expected payload:
      {
        "task_description": "Analyze temperature trends in the dataset...",
        "issue_url": "https://github.com/owner/repo/issues/42",
        "identity": "DataAnalysisVisualizationAgent",  # optional team Role; None = generic
        "identity_class": "data_analysis_agent"        # its capability template (build)
      }
    """
    payload = action.payload
    sender = session_mgr.registry.get_by_id(action.session_id)
    source_agent_session = session_mgr.registry.find_coadvisor(sender.repo) if sender else None
    if not source_agent_session:
        raise ActionDeferred("launch_cosolver is waiting for an active coadvisor")

    repo = source_agent_session.repo
    task_description = payload.get("task_description", "(no task description)")
    issue_url = payload.get("issue_url", "")
    identity = payload.get("identity") or None
    identity_class = payload.get("identity_class") or None
    assignee = payload.get("assignee") or None
    cleaned_issue_url = (
        issue_url.split("?", 1)[0].split("#", 1)[0].rstrip("/") if issue_url else ""
    )
    issue_number = cleaned_issue_url.split("/")[-1] if cleaned_issue_url else None

    print(
        f"[outbox] launch_cosolver: identity={identity!r} "
        f"identity_class={identity_class!r} issue={cleaned_issue_url or '(auto-create)'}"
    )

    if dry_run:
        print(f"[dry-run] ---- would do -> [outbox] launch_cosolver: identity={identity!r} "
              f"identity_class={identity_class!r} issue={cleaned_issue_url or '(auto-create)'}")
        return

    # Build trigger body: task description + assignee so the cosolver knows who to tag
    trigger_body = task_description
    if assignee:
        trigger_body += f"\n\nAssigned to: @{assignee}"

    # Create a trigger for the cosolver
    synthetic_trigger = Trigger(
        kind="cosolver_task",
        url=issue_url,
        title=f"Cosolver task: {task_description[:60]}",
        body=trigger_body,
        actor=f"coadvisor:{source_agent_session.session_id}",
        key=f"cosolver_task_{int(action.timestamp * 1000)}",
        repo=repo,
        number=issue_number,
    )
    target_issue = int(issue_number) if issue_number is not None else None
    if control.read_control(repo).is_held(target_issue):
        raise SessionHeld(f"Delegation for {repo} issue {target_issue} is held")

    # Route to a cosolver (creates one if needed, respects limits), tagging any
    # newly-created instance with the team Identity it embodies.
    decision = session_mgr.route_to_cosolver(
        synthetic_trigger, identity=identity, identity_class=identity_class
    )

    if decision.rejected_reason:
        print(f"[outbox] launch_cosolver rejected: {decision.rejected_reason}")
        return

    delivered = []
    for target in decision.targets:
        sess = target.session
        delivered.append(sess)
        if target.action == "create_and_send":
            # Build runner command with task description
            from sciencehands.app.app import _build_runner_command

            runner_cmd = _build_runner_command(
                runner_script_path, sess, synthetic_trigger, is_main_role=False
            )
            session_mgr.start_session(sess, runner_cmd)
            print(f"[outbox] launched cosolver {sess.session_id}")
        elif target.action == "send":
            session_mgr.send_message_to_session(sess, synthetic_trigger)
            print(f"[outbox] sent task to existing cosolver {sess.session_id}")
        elif target.action == "queue":
            session_mgr.queue_trigger(sess, synthetic_trigger)
            print(f"[outbox] queued task on cosolver {sess.session_id}")
    return delivered


def _execute_launch_swe_agent(
    action: AgentAction,
    session_mgr: SessionManager,
    runner_script_path: str,
    dry_run: bool,
) -> None:
    """
    Coadvisor requests an ephemeral swe-agent for a small, non-scientific task.

    Expected payload:
      {
        "task_description": "Bump the pinned numpy version and fix the import...",
        "issue_url": "https://github.com/owner/repo/issues/42"   # optional
      }
    """
    payload = action.payload
    sender = session_mgr.registry.get_by_id(action.session_id)
    coadvisor = session_mgr.registry.find_coadvisor(sender.repo) if sender else None
    if not coadvisor:
        raise ActionDeferred("launch_swe_agent is waiting for an active coadvisor")

    repo = coadvisor.repo
    task_description = payload.get("task_description", "(no task description)")
    issue_url = payload.get("issue_url", "") or ""
    cleaned_issue_url = (
        issue_url.split("?", 1)[0].split("#", 1)[0].rstrip("/") if issue_url else ""
    )
    issue_number = cleaned_issue_url.split("/")[-1] if cleaned_issue_url else None

    # Diagnostic (symmetric to launch_cosolver): confirms the swe-agent delegation
    # arrived and what it carries, so you can distinguish "coadvisor never delegated"
    # from "delegated but rejected / failed to launch".
    print(
        f"[outbox] launch_swe_agent: task={task_description[:80]!r} "
        f"issue={cleaned_issue_url or '(none)'}"
    )

    if dry_run:
        print(f"[dry-run] would launch swe-agent on {repo}: {task_description[:80]}")
        return

    synthetic_trigger = Trigger(
        kind="swe_agent_task",
        url=issue_url,
        title=f"SWE task: {task_description[:60]}",
        body=task_description,
        actor=f"coadvisor:{coadvisor.session_id}",
        key=f"swe_agent_task_{int(action.timestamp * 1000)}",
        repo=repo,
        number=issue_number,
    )
    target_issue = int(issue_number) if issue_number is not None else None
    if control.read_control(repo).is_held(target_issue):
        raise SessionHeld(f"SWE delegation for {repo} issue {target_issue} is held")

    decision = session_mgr.route_to_swe_agent(synthetic_trigger)
    if decision.rejected_reason:
        print(f"[outbox] launch_swe_agent rejected: {decision.rejected_reason}")
        return

    delivered = []
    for target in decision.targets:
        sess = target.session
        delivered.append(sess)
        if target.action == "create_and_send":
            from sciencehands.app.app import _build_runner_command

            runner_cmd = _build_runner_command(
                runner_script_path, sess, synthetic_trigger, is_main_role=False
            )
            session_mgr.start_session(sess, runner_cmd)
            print(f"[outbox] launched swe-agent {sess.session_id}")
        elif target.action == "send":
            session_mgr.send_message_to_session(sess, synthetic_trigger)
            print(f"[outbox] sent task to existing swe-agent {sess.session_id}")
    return delivered


def _execute_message_cosolver(
    action: AgentAction,
    session_mgr: SessionManager
) -> None:
    """
    Coadvisor routes a message to an Issue-scoped cosolver.

    Expected payload:
      {
        "message": "Request for an update from the coadvisor",
        "issue_url": "https://github.com/owner/repo/issues/42"
      }
    """
    sender = session_mgr.registry.get_by_id(action.session_id)
    source_agent_session = session_mgr.registry.find_coadvisor(sender.repo) if sender else None
    if not source_agent_session:
        raise ActionDeferred("message_cosolver is waiting for an active coadvisor")
    
    repo = source_agent_session.repo
    payload = action.payload
    issue_url = payload.get("issue_url", "")
    if not issue_url:
        print(f"[outbox] message_cosolver: missing issue_url in payload")
        return
    try:
        cleaned_issue_url = (
            issue_url.split("?", 1)[0].split("#", 1)[0].rstrip("/") if issue_url else ""
        )
        cleaned_issue_url = int(cleaned_issue_url.split("/")[-1])
    except Exception as e:
        print(f"[outbox] message_cosolver: error cleaning issue_url '{issue_url}': {e}")
        return
    
    issue_number = cleaned_issue_url
    if control.read_control(source_agent_session.repo).is_held(issue_number):
        raise SessionHeld(
            f"Message to {source_agent_session.repo} issue {issue_number} is held"
        )

    cosolver = session_mgr.registry.find_cosolver_for_issue(repo, issue_number)
    if not cosolver:
        raise ActionDeferred(
            f"message_cosolver is waiting for an active cosolver for {repo} issue {issue_number}"
        )

    message = action.payload.get("message", "(no message from coadvisor)")
    notification = Trigger(
        kind="coadvisor_notification",
        url=issue_url,
        title=f"Coadvisor message from {source_agent_session.session_id}",
        body=message,
        actor=f"coadvisor:{source_agent_session.session_id}",
        key=f"message_{source_agent_session.session_id}_{int(action.timestamp * 1000)}",
        repo=source_agent_session.repo,
        number=issue_number,
    )

    session_mgr.send_message_to_session(cosolver, notification)
    print(f"[outbox] message_cosolver: notified cosolver from {source_agent_session.session_id}")
    return [cosolver]


def _execute_message_coadvisor(
    action: AgentAction,
    session_mgr: SessionManager,
) -> None:
    """
    Cosolver sends a message to the repo's coadvisor.

    Expected payload:
      {
        "message": "Work contract complete. Summary: ..."
      }
    """
    source_session = session_mgr.registry.get_by_id(action.session_id)
    if not source_session:
        return

    coadvisor = session_mgr.registry.find_coadvisor(source_session.repo)
    if not coadvisor:
        raise ActionDeferred(
            f"message_coadvisor is waiting for an active coadvisor for {source_session.repo}"
        )
    if control.read_control(source_session.repo).is_held(session_id=coadvisor.session_id):
        raise SessionHeld(f"Message to {coadvisor.session_id} is held")

    message = action.payload.get("message", "Status update from Cosolver")
    notification = Trigger(
        kind="cosolver_notification",
        url="",
        title=f"Cosolver message from {source_session.session_id}",
        body=message,
        actor=f"cosolver:{source_session.session_id}",
        key=f"message_{source_session.session_id}_{int(action.timestamp * 1000)}",
        repo=source_session.repo,
        number=None,
    )

    session_mgr.send_message_to_session(coadvisor, notification)
    print(f"[outbox] message_coadvisor: notified coadvisor from {source_session.session_id}")
    return [coadvisor]


def _execute_update_status(action: AgentAction, session_mgr: SessionManager) -> None:
    new_status_str = action.payload.get("status", "idle")
    try:
        new_status = SessionStatus(new_status_str)
    except ValueError:
        print(f"[outbox] update_status: unknown status '{new_status_str}'")
        return
    session_mgr.mark_session_status(action.session_id, new_status)
    print(f"[outbox] session {action.session_id} → {new_status.value}")


def _execute_close_session(action: AgentAction, session_mgr: SessionManager) -> None:
    session_mgr.stop_session(action.session_id)
    session = session_mgr.registry.get_by_id(action.session_id)
    if session is not None:
        control.clear_resume_record(session.repo, [session.session_id])
    print(f"[outbox] closed session {action.session_id}")


def _execute_schedule_next_heartbeat(
    action: AgentAction,
    state: Optional[Dict[str, Any]],
    heartbeat_cfg: Optional[HeartbeatConfig],
) -> None:
    """Coadvisor sets the delay (hours) until the next team-management heartbeat.

    Expected payload: ``{"hours": 2.0}``. The value is snapped onto the
    configured ``[min, max]`` grid before scheduling.
    """
    if state is None or heartbeat_cfg is None:
        print("[outbox] schedule_next_heartbeat: no heartbeat context; ignoring")
        return
    requested = action.payload.get("hours")
    snapped = apply_next_heartbeat(state, heartbeat_cfg, requested)
    if snapped is None:
        print(
            f"[outbox] schedule_next_heartbeat ignored (static mode, fixed "
            f"{heartbeat_cfg.static_interval_hours}h); requested {requested!r}"
        )
    else:
        print(f"[outbox] next team heartbeat in {snapped}h (requested {requested!r})")
