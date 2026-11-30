#!/usr/bin/env python3
"""Out-of-band run control for a live ScienceHands daemon.

An operator in a *second* terminal writes a small JSON file; the daemon poll
loop (``app.py``) and every agent runner (``base_runner.py``) read it on their
next tick and act on it. File-based on purpose: it matches how the rest of the
daemon already talks to its sessions (inbox/outbox files, the session registry,
the ``SHUTDOWN`` sentinel) and needs no port, socket, or signal handler to reach
processes that live in separate tmux panes and Docker containers.

Three modes, all resumable — none of them discards agent state:

``running``   Normal operation.
``paused``    *Soft.* Agents finish the step they are on and then hold
              (``conversation.pause()`` takes effect between agent steps).
              Containers and tmux panes stay up, so resuming is instant and the
              conversation is still in memory. The daemon keeps polling GitHub
              and keeps writing triggers to session inboxes, but starts no new
              sessions; queued work drains on resume, in arrival order.
``stopped``   *Hard.* Agent activity is killed now: container reaped, tmux pane
              gone. State survives on the host (persisted conversation, stable
              per-session workspace and conversation id), so a resume restarts
              the session and it reloads its prior history.

Scope is per repo, with optional per-issue overrides::

    {"repo": "o/r", "mode": "paused", "issues": {"12": "running"}, ...}

``mode`` applies to the daemon and every session for the repo. An entry in
``issues`` overrides it for that issue's cosolver only, so one misbehaving agent
can be held while the rest of the repo keeps working.

Missing first-run state resolves to ``running``. Unreadable or malformed
existing state is an explicit error, never permission to release a hold.
"""

from __future__ import annotations

import enum
import hashlib
import json
import os
import shlex
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from sciencehands import paths
from sciencehands.app import file_state

DEFAULT_CONTROL_DIR = "~/.sciencehands_control"
CONTROL_DIR_ENV = "SCIENCEHANDS_CONTROL_DIR"


class RunMode(str, enum.Enum):
    RUNNING = "running"
    PAUSED = "paused"
    STOPPED = "stopped"

    @classmethod
    def coerce(cls, value: Any) -> Optional["RunMode"]:
        """Parse a mode, returning None for anything unrecognized.

        Callers treat None as "not set" and fall back, which is what keeps a
        hand-edited control file from taking the daemon down.
        """
        if isinstance(value, cls):
            return value
        try:
            return cls(str(value).strip().lower())
        except (ValueError, AttributeError):
            return None


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class ControlState:
    """The resolved contents of one repo's control file."""

    repo: str
    mode: RunMode = RunMode.RUNNING
    #: issue number -> per-issue override of ``mode``
    issues: Dict[int, RunMode] = field(default_factory=dict)
    requested_at: str = ""
    actor: str = ""
    note: str = ""
    #: session ids the daemon hard-stopped on behalf of this control file, so a
    #: later resume knows which ones to restart. Recorded here rather than on
    #: AgentSession to keep the registry schema untouched — a STOPPED session is
    #: otherwise indistinguishable from one a human stopped on GitHub.
    stopped_sessions: List[str] = field(default_factory=list)
    pending_stops: List[str] = field(default_factory=list)
    completed_stops: List[str] = field(default_factory=list)
    # One-shot CLI authorization for SWE restarts, including requests awaiting capacity.
    manual_resumes: List[str] = field(default_factory=list)
    revision: int = 0
    reset_hold: str = ""
    work_generation: int = 0

    def effective(self, issue_number: Optional[int] = None, *, session_id: Optional[str] = None) -> RunMode:
        """The mode that applies to a given issue's agent (or the repo at large).

        A per-issue entry always wins, including when it re-enables one agent
        (``issues: {"12": "running"}``) under a repo-wide pause.
        """
        if self.reset_hold or session_id in self.pending_stops:
            return RunMode.STOPPED
        if issue_number is not None and issue_number in self.issues:
            return self.issues[issue_number]
        return self.mode

    def is_held(self, issue_number: Optional[int] = None, *, session_id: Optional[str] = None) -> bool:
        return self.effective(issue_number, session_id=session_id) is not RunMode.RUNNING

    def held_issues(self) -> List[int]:
        return sorted(n for n, m in self.issues.items() if m is not RunMode.RUNNING)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "repo": self.repo,
            "mode": self.mode.value,
            "issues": {str(n): m.value for n, m in sorted(self.issues.items())},
            "requested_at": self.requested_at,
            "actor": self.actor,
            "note": self.note,
            "stopped_sessions": sorted(self.stopped_sessions),
            "pending_stops": sorted(self.pending_stops),
            "completed_stops": sorted(self.completed_stops),
            "manual_resumes": sorted(self.manual_resumes),
            "revision": self.revision,
            "reset_hold": self.reset_hold,
            "work_generation": self.work_generation,
        }

    @classmethod
    def from_dict(cls, repo: str, data: Dict[str, Any]) -> "ControlState":
        if data.get("repo", repo) != repo or RunMode.coerce(data.get("mode", "running")) is None:
            raise RuntimeError(f"Invalid run-control identity or mode for {repo}")
        if not isinstance(data.get("issues", {}), dict):
            raise RuntimeError(f"Invalid issue holds for {repo}")
        issues: Dict[int, RunMode] = {}
        for raw_num, raw_mode in (data.get("issues") or {}).items():
            mode = RunMode.coerce(raw_mode)
            try:
                num = int(raw_num)
            except (TypeError, ValueError):
                raise RuntimeError(f"Invalid issue hold {raw_num!r} for {repo}") from None
            if mode is None:
                raise RuntimeError(f"Invalid issue mode for {repo} #{num}")
            issues[num] = mode
        for name in ("stopped_sessions", "pending_stops", "completed_stops", "manual_resumes"):
            if not isinstance(data.get(name, []), list) or not all(
                isinstance(sid, str) for sid in data.get(name, [])
            ):
                raise RuntimeError(f"Invalid {name} for {repo}")
        for name in ("revision", "work_generation"):
            if type(data.get(name, 0)) is not int or data.get(name, 0) < 0:
                raise RuntimeError(f"Invalid control {name} for {repo}")
        if data.get("reset_hold", "") not in (
            "", "active", "failed", "clear-active", "clear-failed",
        ):
            raise RuntimeError(f"Invalid lifecycle safety hold for {repo}")
        return cls(
            repo=data.get("repo") or repo,
            mode=RunMode.coerce(data.get("mode")) or RunMode.RUNNING,
            issues=issues,
            requested_at=str(data.get("requested_at") or ""),
            actor=str(data.get("actor") or ""),
            note=str(data.get("note") or ""),
            stopped_sessions=[
                str(x) for x in (data.get("stopped_sessions") or []) if x
            ],
            pending_stops=list(data.get("pending_stops", [])),
            completed_stops=list(data.get("completed_stops", [])),
            manual_resumes=list(data.get("manual_resumes", [])),
            revision=data.get("revision", 0),
            reset_hold=data.get("reset_hold", ""),
            work_generation=data.get("work_generation", 0),
        )


# ---------------------------------------------------------------------------
# paths
# ---------------------------------------------------------------------------


def control_dir() -> Path:
    return Path(os.path.expanduser(os.getenv(CONTROL_DIR_ENV, DEFAULT_CONTROL_DIR)))


def repo_slug(repo: str) -> str:
    """``owner/repo`` -> ``owner__repo``, matching the session-id convention."""
    return repo.replace("/", "__")


def control_path(repo: str) -> Path:
    return control_dir() / f"{repo_slug(repo)}.json"


def known_repos() -> List[str]:
    """Repos that have a control file, newest first (for legacy CLI selection)."""
    try:
        files = sorted(
            control_dir().glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True
        )
    except OSError:
        return []
    repos = []
    for p in files:
        if p.name.endswith(".pending.json"):
            continue
        try:
            data = json.loads(p.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        repo = data.get("repo")
        if repo:
            repos.append(str(repo))
    return repos


def last_active_repo() -> Optional[str]:
    path = control_dir() / ".last-active-repo"
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Cannot read last active repo from {path}: {exc}") from exc
    repo = data.get("repo") if isinstance(data, dict) else None
    if (not isinstance(repo, str) or repo.count("/") != 1 or not all(repo.split("/"))
            or any(c.isspace() for c in repo)):
        raise RuntimeError(f"Invalid last active repo in {path}; specify --repo to replace it.")
    return repo


def remember_repo(repo: str) -> None:
    directory = control_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / ".last-active-repo"
    with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as tmp:
        tmp_path = Path(tmp.name)
        try:
            json.dump({"repo": repo}, tmp)
            tmp.write("\n")
            tmp.flush()
            os.replace(tmp_path, path)
        finally:
            tmp_path.unlink(missing_ok=True)


def _atomic_write(path: Path, payload: Dict[str, Any]) -> None:
    file_state.atomic_write(path, payload)


def lifecycle_lock(repo: str, *, blocking: bool = True):
    identity = f"{os.getenv('GH_HOST', 'github.com')}:{repo}:{paths.run_root().resolve()}"
    name = hashlib.sha256(identity.encode()).hexdigest()
    return file_state.lock(control_dir() / "locks" / f"{name}.lifecycle", blocking=blocking)


def daemon_lock(repo: str, role: str):
    identity = f"{os.getenv('GH_HOST', 'github.com')}:{repo}:{role}:{paths.run_root().resolve()}"
    name = hashlib.sha256(identity.encode()).hexdigest()
    return file_state.lock(control_dir() / "locks" / f"{name}.daemon", blocking=False)


# ---------------------------------------------------------------------------
# read / write
# ---------------------------------------------------------------------------


def read_control(repo: str) -> ControlState:
    """Read current state; only a missing file is a first-run default."""
    path = control_path(repo)
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return ControlState(repo=repo)
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Cannot read run control for {repo} at {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"Invalid run control for {repo} at {path}")
    return ControlState.from_dict(repo, data)


def write_control(state: ControlState) -> Path:
    path = control_path(state.repo)
    with file_state.metadata_lock(path):
        current = read_control(state.repo)
        if state.revision != current.revision:
            raise RuntimeError(f"Run control for {state.repo} changed concurrently; reload before writing")
        state.revision += 1
        _atomic_write(path, state.to_dict())
    return path


def set_mode(
    repo: str,
    mode: RunMode,
    issue_number: Optional[int] = None,
    actor: str = "",
    note: str = "",
) -> ControlState:
    """Set the repo-wide mode, or one issue's override when ``issue_number`` is given.

    Resuming a single issue *removes* its override rather than pinning it to
    ``running``, so it goes back to following the repo-wide mode instead of
    silently ignoring a later repo-wide pause.
    """
    with file_state.metadata_lock(control_path(repo)):
        state = read_control(repo)
        if mode is RunMode.STOPPED:
            state.completed_stops = []
        if issue_number is None:
            state.mode = mode
            if mode is RunMode.RUNNING:
                state.issues = {}
                state.completed_stops = []
        elif mode is RunMode.RUNNING:
            state.issues.pop(issue_number, None)
            state.completed_stops = []
        else:
            state.issues[issue_number] = mode
        state.requested_at = _utc_now()
        state.actor = actor or os.getenv("USER", "")
        state.note = note
        write_control(state)
    return state


def record_stopped(repo: str, session_ids: List[str], *, resumable: bool = True) -> None:
    """Remember which sessions a hard stop tore down, for the eventual resume."""
    if not session_ids:
        return
    with file_state.metadata_lock(control_path(repo)):
        state = read_control(repo)
        if resumable:
            state.stopped_sessions = sorted(set(state.stopped_sessions) | set(session_ids))
        state.pending_stops = sorted(set(state.pending_stops) - set(session_ids))
        state.completed_stops = sorted(set(state.completed_stops) | set(session_ids))
        write_control(state)


def record_pending_stop(repo: str, session_id: str, *, resumable: bool = False) -> None:
    with file_state.metadata_lock(control_path(repo)):
        state = read_control(repo)
        state.pending_stops = sorted(set(state.pending_stops) | {session_id})
        state.manual_resumes = sorted(set(state.manual_resumes) - {session_id})
        if resumable:
            state.stopped_sessions = sorted(set(state.stopped_sessions) | {session_id})
        write_control(state)


def clear_stopped(repo: str, session_ids: Optional[List[str]] = None) -> None:
    """Forget stopped sessions once restarted (or all of them when None)."""
    with file_state.metadata_lock(control_path(repo)):
        state = read_control(repo)
        if session_ids is None:
            state.stopped_sessions = []
            state.manual_resumes = []
        else:
            state.stopped_sessions = sorted(set(state.stopped_sessions) - set(session_ids))
            state.manual_resumes = sorted(set(state.manual_resumes) - set(session_ids))
        write_control(state)


def clear_resume_record(repo: str, session_ids: List[str]) -> None:
    """Drop hard-stop resume eligibility once a session is launched or retired.

    A stale record would otherwise let a later crash or completion of the same
    session id be restarted without a new operator stop.
    """
    ids = set(session_ids)
    with file_state.metadata_lock(control_path(repo)):
        state = read_control(repo)
        if not ids & (
            set(state.stopped_sessions) | set(state.completed_stops) | set(state.manual_resumes)
        ):
            return
        state.stopped_sessions = sorted(set(state.stopped_sessions) - ids)
        state.completed_stops = sorted(set(state.completed_stops) - ids)
        state.manual_resumes = sorted(set(state.manual_resumes) - ids)
        write_control(state)


def request_session_resume(
    repo: str, session_id: str, *, issue_number: Optional[int] = None,
) -> ControlState:
    """Authorize one stopped session without releasing repository or issue holds."""
    with lifecycle_lock(repo), file_state.metadata_lock(control_path(repo)):
        state = read_control(repo)
        if state.is_held(issue_number, session_id=session_id):
            raise RuntimeError(
                f"{session_id} is held; release its repository/issue hold before requesting a restart"
            )
        state.stopped_sessions = sorted(set(state.stopped_sessions) | {session_id})
        state.manual_resumes = sorted(set(state.manual_resumes) | {session_id})
        state.requested_at = _utc_now()
        write_control(state)
        return state


def set_reset_hold(repo: str, hold: str) -> None:
    if hold not in ("", "active", "failed", "clear-active", "clear-failed"):
        raise ValueError(f"Invalid lifecycle safety hold: {hold}")
    with file_state.metadata_lock(control_path(repo)):
        state = read_control(repo)
        state.reset_hold = hold
        write_control(state)


def discard_resume_work(repo: str, *, advance_generation: bool = False) -> None:
    with file_state.metadata_lock(control_path(repo)):
        state = read_control(repo)
        state.stopped_sessions = []
        state.pending_stops = []
        state.completed_stops = []
        state.manual_resumes = []
        if advance_generation:
            state.work_generation += 1
        write_control(state)


# ---------------------------------------------------------------------------
# pending-trigger spool
# ---------------------------------------------------------------------------
#
# While paused the daemon keeps polling GitHub, which advances the cursors in
# its state file — so a trigger that cannot be delivered *now* (it would have
# to start a new session, and pausing means starting none) has to be parked
# somewhere durable or the work is silently lost. Triggers bound for a session
# that already exists go to that session's inbox as usual; only the ones with
# nowhere to go land here, and they are replayed through the normal dispatch
# path on resume.


def spool_path(repo: str) -> Path:
    return control_dir() / f"{repo_slug(repo)}.pending.json"


def spool_triggers(
    repo: str, trigger_dicts: List[Dict[str, Any]], *, owner_role: str = "coadvisor",
) -> int:
    """Append undeliverable triggers to the repo's spool, de-duped by key.

    Returns the number actually added; existing unreadable work is never replaced.
    """
    if not trigger_dicts:
        return 0
    path = spool_path(repo)
    with file_state.metadata_lock(path):
        existing = read_spool(repo)
        seen = {(t.get("owner_role", "coadvisor"), t.get("key")) for t in existing}
        added = []
        for trigger in trigger_dicts:
            identity = (owner_role, trigger.get("key"))
            if identity not in seen:
                added.append({**trigger, "owner_role": owner_role})
                seen.add(identity)
        if added:
            _atomic_write(
                path, {"repo": repo, "updated_at": _utc_now(), "triggers": existing + added}
            )
    return len(added)


def read_spool(repo: str, *, owner_role: Optional[str] = None) -> List[Dict[str, Any]]:
    with file_state.metadata_lock(spool_path(repo)):
        try:
            data = json.loads(spool_path(repo).read_text())
        except FileNotFoundError:
            return []
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Cannot read pending work for {repo}: {exc}") from exc
        if (
            not isinstance(data, dict) or data.get("repo", repo) != repo
            or not isinstance(data.get("triggers"), list)
            or not all(isinstance(trigger, dict) for trigger in data["triggers"])
        ):
            raise RuntimeError(f"Invalid pending work for {repo}")
        return [
            trigger for trigger in data["triggers"]
            if owner_role is None or trigger.get("owner_role", "coadvisor") == owner_role
        ]


def acknowledge_spool(repo: str, keys: List[str], *, owner_role: str = "coadvisor") -> None:
    with file_state.metadata_lock(spool_path(repo)):
        existing = read_spool(repo)
        remaining = [
            trigger for trigger in existing
            if trigger.get("key") not in keys or trigger.get("owner_role", "coadvisor") != owner_role
        ]
        if remaining != existing:
            _atomic_write(spool_path(repo), {"repo": repo, "triggers": remaining, "updated_at": _utc_now()})


def drain_spool(repo: str) -> List[Dict[str, Any]]:
    """Explicitly remove all queued work, not used for routine delivery."""
    with file_state.metadata_lock(spool_path(repo)):
        triggers = read_spool(repo)
        spool_path(repo).unlink(missing_ok=True)
        return triggers


def spool_depth(repo: str) -> int:
    return len(read_spool(repo))


def recovery_commands(
    repo: str, session_id: str, *, issue_number: Optional[int], role: str
) -> List[str]:
    """The operator commands that let a crashed session relaunch.

    A crash alone never authorizes a relaunch: the session has to be stopped
    first, which records it as eligible, and then resumed.
    """
    scope = f" --issue {issue_number}" if issue_number is not None else ""
    commands = [
        f"sciencehands stop --repo {repo}{scope}",
        f"# Wait for the poller to log: control: stopped {session_id}",
        f"sciencehands resume --repo {repo}{scope}",
    ]
    if role == "swe-agent":
        commands.append(
            f"sciencehands resume --repo {repo} --session-id {shlex.quote(session_id)}"
        )
    return commands
