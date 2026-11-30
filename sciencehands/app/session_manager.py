#!/usr/bin/env python3
"""
Session Manager for ScienceHands multi-agent architecture.

Session scoping:
  - The main agent (coadvisor) is REPO-scoped — one session per repo, handles all
    issues for that repo.
  - Cosolvers are (REPO, ISSUE)-scoped — one session per GitHub Issue the
    coadvisor delegated work to. A follow-up `launch_cosolver` action for the
    same issue is sent to the existing cosolver via its inbox; a delegation for
    a *different* issue spawns a separate cosolver (subject to MAX_COSOLVERS).
"""

from __future__ import annotations

import json
from copy import deepcopy
import os
import re
import shutil
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from sciencehands import paths
from sciencehands.settings import SHELL_PINNED_ENV, runner_env, runner_env_keys
from sciencehands.app import control, file_state, runner_lock
from sciencehands.app.data_models import (
    AgentRole,
    AgentSession,
    RoutingDecision,
    RoutingTarget,
    SessionStatus,
    Trigger,
)

TMUX_BIN = shutil.which("tmux") or "tmux"
DOCKER_BIN = shutil.which("docker") or "docker"
DEBUG = True


def role_owned_by(role: AgentRole, owner_role: AgentRole) -> bool:
    return role is owner_role or (
        owner_role is AgentRole.COADVISOR and role in (AgentRole.COSOLVER, AgentRole.SWE_AGENT)
    )

class SessionHeld(RuntimeError):
    pass


class RecoveryRequired(SessionHeld):
    """A prior session cannot relaunch until the operator stops and resumes it."""

    def __init__(self, message: str, session: "AgentSession") -> None:
        super().__init__(message)
        self.session = session


def _check_relaunch(prior: "AgentSession", state: "control.ControlState") -> None:
    """Raise SessionHeld unless ``prior`` may be relaunched now.

    A STOPPED session (operator stop, retirement, or reset) relaunches; a CRASHED
    one only with an explicit stop's resume record. Holds and unfinished stops
    always defer the launch.
    """
    sid = prior.session_id
    if sid in state.pending_stops or state.is_held(prior.issue_number, session_id=sid):
        raise SessionHeld(f"{sid} is held or has an unfinished stop; launch remains pending")
    if prior.status is SessionStatus.STOPPED:
        return
    if prior.status is SessionStatus.CRASHED and sid in state.stopped_sessions:
        return
    raise RecoveryRequired(
        f"{sid} is {prior.status.value} without explicit resume "
        "eligibility; stop/recover the session before routing new work",
        prior,
    )

def _dbg(msg: str) -> None:
    if DEBUG:
        ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
        print(f"[{ts}] [sessions] {msg}")


# Token-usage keys tracked in AgentSession.banked_tokens (mirrors the "combined"
# block base_runner._log_token_usage writes to usage.json). Kept alongside
# banked_cost so the cost tracker can sum a session's full history even after
# usage.json has been wiped by a restart. Shared with sciencehands.app.cost_tracker.
BANKABLE_TOKEN_FIELDS = (
    "prompt_tokens",
    "completion_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
)


def _bank_usage_snapshot(session: AgentSession, ws_dir: str) -> None:
    """Fold a prior runner's final usage.json into ``session``'s durable banked
    totals. Called right before start_session() wipes usage.json, so a restart
    (including resuming the same (repo, issue) cosolver) doesn't lose already-
    spent cost. Best-effort: a missing/unreadable file leaves the banked totals
    untouched rather than raising.
    """
    usage_file = Path(ws_dir) / "usage.json"
    if not usage_file.exists():
        return
    try:
        snap = json.loads(usage_file.read_text())
    except (json.JSONDecodeError, OSError) as e:
        _dbg(f"could not bank usage snapshot for {session.session_id}: {e}")
        return
    combined = snap.get("combined") or {}
    banked = dict(session.banked_tokens or {})
    for key in BANKABLE_TOKEN_FIELDS:
        banked[key] = banked.get(key, 0) + combined.get(key, 0)
    session.banked_tokens = banked
    session.banked_cost = (session.banked_cost or 0.0) + (combined.get("cost", 0.0) or 0.0)


# ---------------------------------------------------------------------------
# tmux helpers
# ---------------------------------------------------------------------------


def _exact_session(name: str) -> str:
    """A ``-t`` target that matches the session called ``name`` and nothing else.

    A bare target is not an exact match in tmux. ``-t sh_x_1`` falls back to the
    prefix ``sh_x_1*`` (so it finds ``sh_x_10``), and ``-t ""`` means the current
    or most recent session, whatever it is called. A session record with no tmux
    name would then kill a stranger's session. The ``=`` prefix turns both
    fallbacks off.
    """
    return f"={name}"


def tmux_session_exists(name: str) -> bool:
    if not name:
        return False
    try:
        subprocess.run(
            [TMUX_BIN, "has-session", "-t", _exact_session(name)],
            check=True,
            capture_output=True,
        )
        return True
    except subprocess.CalledProcessError as exc:
        error = exc.stderr or b""
        error = error.decode(errors="replace") if isinstance(error, bytes) else error
        if any(detail in error for detail in ("can't find session", "no server running", "No such file or directory", "Connection refused")):
            return False
        raise RuntimeError(f"Cannot observe tmux session {name}: {error.strip()}") from exc
    except OSError as exc:
        raise RuntimeError(f"Cannot observe tmux session {name}: {exc}") from exc


def tmux_create_session(
    name: str, command: str, working_dir: Optional[str] = None
) -> None:
    cmd = [TMUX_BIN, "new-session", "-d", "-s", name]
    if working_dir:
        cmd += ["-c", working_dir]
    cmd += [command]
    _dbg(f"tmux create: {' '.join(cmd)}")
    subprocess.run(cmd, check=True, capture_output=True)


def sanitize_tmux_name(name: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_]", "_", name)


def role_owned_by(role: AgentRole, owner_role: AgentRole) -> bool:
    return role is owner_role or (
        owner_role is AgentRole.COADVISOR and role in (AgentRole.COSOLVER, AgentRole.SWE_AGENT)
    )


def tmux_send_keys(name: str, keys: str) -> None:
    if not name:
        raise ValueError("tmux_send_keys needs a session name")
    # A pane target, so the session part needs its window separator.
    subprocess.run(
        [TMUX_BIN, "send-keys", "-t", f"{_exact_session(name)}:", keys, "Enter"],
        check=True,
        capture_output=True,
    )


def tmux_kill_session(name: str) -> None:
    if not name:
        return
    try:
        subprocess.run(
            [TMUX_BIN, "kill-session", "-t", _exact_session(name)],
            check=True,
            capture_output=True,
        )
    except subprocess.CalledProcessError:
        if tmux_session_exists(name):
            raise


def read_runner_status(workspace_dir: Optional[str]) -> Optional[dict]:
    """The runner's last ``status.json`` write, or None if there is none."""
    if not workspace_dir:
        return None
    try:
        data = json.loads((Path(workspace_dir) / "status.json").read_text())
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def write_terminal_status(
    workspace_dir: Optional[str], status: SessionStatus, detail: str
) -> None:
    """Record a terminal state the runner could not write itself.

    A runner that is killed, or stopped by the manager, leaves its last live
    status (usually ``running``) in ``status.json``; this overwrites it so the
    file agrees with the registry.
    """
    if not workspace_dir or not Path(workspace_dir).is_dir():
        return
    status_file = Path(workspace_dir) / "status.json"
    try:
        status_file.write_text(
            json.dumps({"status": status.value, "detail": detail, "ts": time.time()})
        )
    except OSError as exc:
        _dbg(f"could not update {status_file}: {exc}")


def container_exists(container_id: str) -> bool:
    try:
        proc = subprocess.run(
            [DOCKER_BIN, "inspect", "--type", "container", "--format", "{{.Id}}", container_id],
            capture_output=True, text=True, timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"Cannot observe container {container_id}: {exc}") from exc
    if proc.returncode == 0:
        return True
    error = (proc.stderr or "").strip()
    if _is_missing_container_error(error):
        return False
    raise RuntimeError(f"Cannot observe container {container_id}: {error}")


def _is_missing_container_error(error: str) -> bool:
    error = error.lower()
    return "no such object" in error or "no such container" in error


def _is_container_removal_in_progress_error(error: str) -> bool:
    error = error.lower()
    return "removal of container" in error and "already in progress" in error


def _wait_for_container_removal(container_id: str) -> bool:
    deadline = time.monotonic() + 5
    while True:
        if not container_exists(container_id):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)


def docker_stop_container(container_id: str) -> None:
    """Remove an owned agent container and verify that it is absent.

    The agent container is started detached (``docker run -d --rm``) inside the
    runner's ``with DockerWorkspace(...)`` block, so it is owned by the Docker
    daemon — NOT a child of the tmux/runner process. ``tmux kill-session`` (how
    we stop a session) delivers SIGHUP to the runner and does NOT unwind that
    ``with`` block, so the container would otherwise leak. The runner records its
    container id to ``<workspace_dir>/container.id``; we stop it explicitly here.
    ``--rm`` then auto-removes it.

    Takes an id or a container name — ``stop_agent_containers`` reaps by name,
    because a leaked container is found by name and has no id recorded anywhere.
    """
    if not container_id:
        return
    if not container_exists(container_id):
        return
    # A raw id is unreadable past its prefix; a name is unreadable if truncated.
    handle = (
        container_id[:12] if re.fullmatch(r"[0-9a-f]{13,}", container_id) else container_id
    )
    try:
        try:
            subprocess.run(
                [DOCKER_BIN, "stop", container_id],
                check=True,
                capture_output=True,
                timeout=30,
            )
        except subprocess.CalledProcessError as e:
            if not container_exists(container_id):
                return
            if _is_container_removal_in_progress_error(str(e.stderr or "")):
                if _wait_for_container_removal(container_id):
                    return
            raise
        if container_exists(container_id):
            try:
                subprocess.run(
                    [DOCKER_BIN, "rm", container_id],
                    check=True,
                    capture_output=True,
                    timeout=30,
                )
            except subprocess.CalledProcessError as e:
                if not container_exists(container_id):
                    return
                if _is_container_removal_in_progress_error(str(e.stderr or "")):
                    if _wait_for_container_removal(container_id):
                        return
                raise
        if container_exists(container_id):
            raise RuntimeError(f"Container {handle} still exists after teardown")
        _dbg(f"docker stopped container {handle}")
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError) as e:
        detail = str(e)
        if isinstance(e, subprocess.CalledProcessError) and e.stderr:
            stderr = (
                e.stderr.decode(errors="replace")
                if isinstance(e.stderr, bytes)
                else str(e.stderr)
            )
            detail = stderr or detail
        raise RuntimeError(f"Container teardown incomplete for {handle}: {detail}") from e


# ---------------------------------------------------------------------------
# Finding agent containers when the host has forgotten about them
# ---------------------------------------------------------------------------

#: Name the agent SDK gives every agent-server container it starts. We do not
#: choose it, but it is the only handle left on a container whose session is no
#: longer recorded anywhere on this machine.
AGENT_CONTAINER_PREFIX = "agent-server-"


def run_root() -> Path:
    """Root directory the runners keep per-session state under.

    One reader for ``SCIENCEHANDS_RUN_ROOT`` so that whatever creates a session's
    workspace, whatever deletes it, and the container discovery below can never
    disagree about where sessions live.
    """
    return paths.run_root()


def session_id_belongs_to_repo(session_id: str, repo: str) -> bool:
    """Whether ``session_id`` was minted for ``repo``.

    Anchored on purpose. Session ids embed the repo as ``owner__repo`` and end in
    a role-specific suffix (see the ``_make_*_session_id`` builders): ``_<index>``,
    ``__issue<n>``, or ``__<millis>``. A bare substring test would read
    ``sh_coadvisor_acme__widgets_staging_0`` as belonging to ``acme/widgets`` and
    reap a different repo's agent.
    """
    slug = re.escape(repo.replace("/", "__"))
    # Role segment: AgentRole values are lowercase words, one of which ("swe-agent")
    # is hyphenated; `_make_swe_agent_session_id` shortens it to "swe".
    return bool(re.fullmatch(
        rf"sh_(?:coadvisor|cosolver|swe|swe-agent|simulated_research_advisor)_{slug}(?:_\d+|__issue\d+|__\d+)",
        session_id,
    ))


def _docker_out(args: List[str]) -> str:
    """Read Docker output without treating an unavailable daemon as empty state."""
    try:
        proc = subprocess.run(
            [DOCKER_BIN, *args], capture_output=True, text=True, timeout=30
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError(f"docker {args[0]} unavailable: {e}") from e
    if proc.returncode != 0:
        error = (proc.stderr or "").strip()
        if args[0] == "inspect" and _is_missing_container_error(error):
            return ""
        raise RuntimeError(f"docker {args[0]} failed: {error[:200]}")
    return proc.stdout


def _container_session_id(container: str) -> Optional[str]:
    """Session id a running agent container was started for, or None.

    Recovered from the container's own mount table: the runner binds
    ``<run root>/<session id>/agent_conversations`` into it, so Docker is holding
    a copy of the attribution even after every host-side record of the session
    has been deleted.
    """
    roots = {run_root(), Path(os.path.realpath(run_root()))}
    mounts = _docker_out(
        ["inspect", container, "--format", "{{range .Mounts}}{{.Source}}\n{{end}}"]
    )
    for line in mounts.splitlines():
        source = line.strip()
        if not source:
            continue
        for root in roots:
            try:
                rel = Path(source).relative_to(root)
            except ValueError:
                continue
            if rel.parts:
                return rel.parts[0]
    return None


def running_agent_containers() -> Dict[str, Optional[str]]:
    """``{container name: session id or None}`` for every running agent container.

    A None value means the container is an agent server we cannot tie to any
    session — someone else's, or one started with a different run root.
    """
    listing = _docker_out(
        ["ps", "-a", "--filter", f"name={AGENT_CONTAINER_PREFIX}", "--format", "{{.Names}}"]
    )
    names = [n for n in listing.split() if n.startswith(AGENT_CONTAINER_PREFIX)]
    return {name: _container_session_id(name) for name in names}


def agent_containers_for_repo(repo: str) -> List[str]:
    """Names of the running agent containers whose session id points at ``repo``."""
    return sorted(
        name
        for name, session_id in running_agent_containers().items()
        if session_id and session_id_belongs_to_repo(session_id, repo)
    )


def stop_agent_containers(
    repo: str, log: Callable[[str], None] = _dbg
) -> List[str]:
    """Stop every running agent container belonging to ``repo``. Returns their names.

    Asks Docker instead of the session registry because the registry is not
    durable: ``run_app.sh --clear-sessions`` deletes it *and* the whole run root —
    every ``container.id`` with it — without stopping a single container, so a
    leaked agent server can be invisible to every record on the host while it is
    still polling GitHub. The container itself still knows which session it
    served, so this reaches the ones nothing else can.

    Containers we cannot attribute are left running: at that point there is no way
    to tell a leak of ours from a container that is not ours to kill.
    """
    stopped: List[str] = []
    for name in agent_containers_for_repo(repo):
        log(f"  reaping container {name}")
        docker_stop_container(name)
        stopped.append(name)
    return stopped


def session_container_ids(session: AgentSession) -> List[str]:
    containers = {
        name for name, sid in running_agent_containers().items() if sid == session.session_id
    }
    if session.workspace_dir:
        path = Path(session.workspace_dir) / "container.id"
        try:
            recorded = path.read_text().strip()
        except FileNotFoundError:
            recorded = ""
        if recorded and container_exists(recorded):
            if _container_session_id(recorded) != session.session_id:
                raise RuntimeError(f"Cannot verify container ownership for {session.session_id}: {recorded}")
            containers.add(recorded)
    return sorted(containers)


def session_runner_alive(session: AgentSession) -> bool:
    alive = runner_lock.runner_alive(session.workspace_dir) if session.workspace_dir else None
    return alive if alive is not None else tmux_session_exists(session.tmux_session_name)


def session_is_live(session: AgentSession) -> bool:
    return bool(session_container_ids(session)) or session_runner_alive(session)


def runner_log_tail(workspace_dir: Optional[str], n: int = 25) -> str:
    """Last ``n`` non-empty-ish lines of a session's runner.log, or "" if none.

    Used for post-mortem context when a session crashes — surfaced both to the
    operator (stdout) and to the coadvisor (crash notification body).
    """
    if not workspace_dir:
        return ""
    log_path = Path(workspace_dir) / "runner.log"
    try:
        text = log_path.read_text(errors="replace")
    except OSError:
        return ""
    return "\n".join(text.splitlines()[-n:]).strip()


def tmux_capture_pane(name: str, lines: int = 50) -> str:
    try:
        result = subprocess.run(
            [TMUX_BIN, "capture-pane", "-t", name, "-p", "-S", f"-{lines}"],
            check=True,
            capture_output=True,
            text=True,
        )
        return result.stdout
    except subprocess.CalledProcessError:
        return ""


# ---------------------------------------------------------------------------
# Session Registry
# ---------------------------------------------------------------------------


class SessionRegistry:
    def __init__(self, path: Optional[Path] = None):
        self.path = path if path is not None else paths.session_registry_path()
        self.sessions: Dict[str, AgentSession] = {}
        self._saved: Dict[str, dict] = {}
        # The daemon reloads the registry several times per poll; say that it
        # is missing once, not on every reload, until the file appears.
        self._reported_missing = False
        self._load()

    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text())
            if not isinstance(data, dict) or not isinstance(data.get("sessions", {}), dict):
                raise ValueError("expected a sessions object")
            loaded = {sid: AgentSession.from_dict(sd) for sid, sd in data.get("sessions", {}).items()}
        except FileNotFoundError:
            self.sessions.clear()
            self._saved.clear()
            if not self._reported_missing:
                _dbg(f"no session registry at {self.path} yet; starting fresh")
                self._reported_missing = True
            return
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise RuntimeError(f"Cannot read session registry {self.path}: {exc}") from exc
        self._reported_missing = False
        for sid, fresh in loaded.items():
            if sid in self.sessions:
                self.sessions[sid].__dict__.update(fresh.__dict__)
            else:
                self.sessions[sid] = fresh
        for sid in set(self.sessions) - set(loaded):
            del self.sessions[sid]
        self._saved = deepcopy({sid: s.to_dict() for sid, s in self.sessions.items()})

    def save(self) -> None:
        local = {sid: s.to_dict() for sid, s in self.sessions.items()}
        with file_state.metadata_lock(self.path):
            data = json.loads(self.path.read_text()) if self.path.exists() else {}
            rows = data.setdefault("sessions", {})
            for sid in self._saved.keys() - local.keys():
                if sid in rows and rows[sid] != self._saved[sid]:
                    raise RuntimeError(f"Session {sid} changed concurrently; reload before removing")
                rows.pop(sid, None)
            for sid, row in local.items():
                before = self._saved.get(sid)
                if before == row:
                    continue
                if before is None and sid in rows:
                    if rows[sid] != row:
                        raise RuntimeError(f"Session {sid} was created concurrently; reload before saving")
                    continue
                if before is not None and sid not in rows:
                    raise RuntimeError(f"Session {sid} was removed by another owner; reload before saving")
                latest = rows.setdefault(sid, {})
                for key, value in row.items():
                    if before is None or before.get(key) != value:
                        if key == "updated_at" and isinstance(latest.get(key), str):
                            value = max(value, latest[key])
                        elif before is not None and latest.get(key, before.get(key)) not in (before.get(key), value):
                            raise RuntimeError(f"Session {sid} field {key} changed concurrently; reload before saving")
                        latest[key] = value
            data["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            file_state.atomic_write(self.path, data)
            self._load()

    def refresh(self) -> None:
        with file_state.metadata_lock(self.path):
            self._load()

    def get_by_id(self, session_id: str) -> Optional[AgentSession]:
        return self.sessions.get(session_id)

    @staticmethod
    def _is_active(session: AgentSession) -> bool:
        return session.status not in (SessionStatus.STOPPED, SessionStatus.CRASHED)

    def find_main(
        self,
        repo: str,
        role: AgentRole,
        preferred_session_id: Optional[str] = None,
    ) -> Optional[AgentSession]:
        """Find the active main session for a repo/role pair.
        Returns the preferred session if it's active and matches repo/role, otherwise the first active session that matches repo/role, otherwise None.
        """
        if preferred_session_id:
            preferred = self.sessions.get(preferred_session_id)
            if (
                preferred
                and preferred.repo == repo
                and preferred.role == role
                and self._is_active(preferred)
            ):
                return preferred

        for s in self.sessions.values():
            if s.repo == repo and s.role == role and self._is_active(s):
                return s
        return None

    def find_coadvisor(self, repo: Optional[str] = None) -> Optional[AgentSession]:
        """Compatibility helper for coadvisor lookups."""
        for s in self.sessions.values():
            if (
                s.role == AgentRole.COADVISOR
                and (repo is None or s.repo == repo)
                and self._is_active(s)
            ):
                return s
        return None

    def find_cosolvers(
        self, repo: str, *, include_stopped: bool = False, include_crashed: bool = False
    ) -> List[AgentSession]:
        """Find cosolvers for a repo, optionally including stopped or crashed sessions.

        By default both are excluded, so routing callers see only active slots.
        """
        return [
            s
            for s in self.sessions.values()
            if s.role == AgentRole.COSOLVER
            and s.repo == repo
            and (include_crashed or s.status is not SessionStatus.CRASHED)
            and (include_stopped or s.status is not SessionStatus.STOPPED)
        ]

    def find_cosolver_for_issue(
        self, repo: str, issue_number: int
    ) -> Optional[AgentSession]:
        """Return the active cosolver dedicated to (repo, issue_number), or None.

        "Active" = status not in STOPPED/CRASHED. The caller is expected to
        re-verify tmux liveness before sending — a crashed-but-not-reaped
        session may still appear here until the next reconcile_tmux() tick.
        """
        for s in self.sessions.values():
            if (
                s.role == AgentRole.COSOLVER
                and s.repo == repo
                and s.issue_number == issue_number
                and s.status not in (SessionStatus.STOPPED, SessionStatus.CRASHED)
            ):
                return s
        return None

    def active_cosolvers(self, repo: Optional[str] = None) -> List[AgentSession]:
        """Count running/starting cosolver sessions."""
        return [
            s
            for s in self.sessions.values()
            if s.role == AgentRole.COSOLVER
            and s.status in (SessionStatus.STARTING, SessionStatus.RUNNING)
            and (repo is None or s.repo == repo)
        ]

    def find_swe_agents(self, repo: str) -> List[AgentSession]:
        """All active swe-agent sessions for a repo (any task). Used to enforce
        the per-repo ``max_swe_agents`` cap."""
        return [
            s
            for s in self.sessions.values()
            if s.role == AgentRole.SWE_AGENT
            and s.repo == repo
            and s.status not in (SessionStatus.STOPPED, SessionStatus.CRASHED)
        ]

    def all_active(self) -> List[AgentSession]:
        return [
            s
            for s in self.sessions.values()
            if s.status not in (SessionStatus.STOPPED, SessionStatus.CRASHED)
        ]

    def register(self, session: AgentSession) -> None:
        self.sessions[session.session_id] = session
        self.save()

    def remove(self, session_id: str) -> None:
        self.sessions.pop(session_id, None)
        self.save()

    def reconcile_tmux(
        self, owner_role: Optional[AgentRole] = None, repo: Optional[str] = None
    ) -> List[AgentSession]:
        """Sync session status with whether its runner process is actually there.

        Liveness comes from the runner's lock (see ``runner_lock``), which the OS
        releases the moment the runner exits. The tmux session is only a fallback
        for a runner that has not taken the lock yet: the launcher keeps tmux open
        for an hour after the runner exits, so a live tmux session proves nothing.

        - Runner reported ``crashed``, or its lock is free without a final
          ``stopped``, or (no lock) its tmux session is gone: CRASHED, and
          ``status.json`` is rewritten to match.
        - Lock free after the runner wrote ``stopped``: a clean exit, STOPPED.
        - Otherwise a STARTING session is promoted to RUNNING.

        Returns the sessions transitioned to CRASHED *on this call* (empty if
        none), so the daemon can notify the coadvisor about them exactly once —
        a crashed session is skipped on subsequent calls, so it can't re-notify.
        """
        changed = False
        newly_crashed: List[AgentSession] = []
        for s in list(self.sessions.values()):
            if repo is not None and s.repo != repo:
                continue
            if owner_role is not None and not role_owned_by(s.role, owner_role):
                continue
            if s.status in (SessionStatus.STOPPED, SessionStatus.CRASHED):
                continue
            reported = (read_runner_status(s.workspace_dir) or {}).get("status")
            locked = runner_lock.runner_alive(s.workspace_dir) if s.workspace_dir else None

            if reported == SessionStatus.CRASHED.value:
                cause = "runner status reports CRASHED"
            elif locked is False and reported == SessionStatus.STOPPED.value:
                _dbg(f"session {s.session_id} ({s.role.value}) runner exited cleanly — marking STOPPED")
                s.status = SessionStatus.STOPPED
                s.touch()
                changed = True
                continue
            elif s.status is SessionStatus.STARTING and locked is not True:
                exited = bool(s.workspace_dir and (Path(s.workspace_dir) / "runner.exit").exists())
                if tmux_session_exists(s.tmux_session_name) and not exited:
                    continue
                cause = "launcher exited before runner ownership was established"
            elif locked is False:
                cause = f"runner process gone (last status: {reported or 'none'})"
            elif locked is None and not tmux_session_exists(s.tmux_session_name):
                cause = "tmux gone"
            else:
                cause = None

            if cause:
                _dbg(
                    f"session {s.session_id} ({s.role.value}) {cause} — marking CRASHED"
                )
                if reported != SessionStatus.CRASHED.value:
                    write_terminal_status(
                        s.workspace_dir, SessionStatus.CRASHED, f"marked by daemon: {cause}"
                    )
                # Surface a tail of runner.log so the operator gets immediate
                # post-mortem context instead of just "CRASHED". Bounded so
                # we don't spam stdout if the runner happened to log a lot.
                log_path = Path(s.workspace_dir or "") / "runner.log"
                if s.workspace_dir and log_path.exists():
                    try:
                        text = log_path.read_text(errors="replace")
                        tail = "\n".join(text.splitlines()[-40:])
                        if tail.strip():
                            _dbg(
                                f"  last 40 lines of {log_path}:\n"
                                f"  ----------------------------------------\n"
                                f"{tail}\n"
                                f"  ----------------------------------------"
                            )
                    except OSError as e:
                        _dbg(f"  could not read {log_path}: {e}")
                else:
                    _dbg(
                        f"  no runner.log at {log_path} — "
                        f"if this persists, the launcher may be failing before "
                        f"reaching its tee redirect; check tmux_create_session output"
                    )
                s.status = SessionStatus.CRASHED
                s.touch()
                changed = True
                newly_crashed.append(s)
            elif s.status is SessionStatus.STARTING:
                # The only place STARTING is revised upward. `start_session`
                # sets STARTING and nothing else advanced it, so a healthy
                # session read "starting" for its entire life — `sciencehands
                # status` showed a coadvisor that had been working for hours as
                # still starting. PAUSED is deliberately not touched: a soft-held
                # session also has a live pane, and only reconcile_run_control
                # may clear that.
                s.status = SessionStatus.RUNNING
                s.touch()
                changed = True
        if changed:
            self.save()
        return newly_crashed


def migrate_shared_registry(repo: str, dest: Path, shared: Path) -> int:
    """Move ``repo``'s rows from the old shared registry into its own file.

    Runs once per repo: only when ``dest`` does not exist yet. Rows for other
    repos stay in ``shared`` until their own daemon starts; ``shared`` is removed
    once it is empty. Returns how many sessions moved.
    """
    if dest == shared:
        return 0
    with file_state.metadata_lock(shared), file_state.metadata_lock(dest):
        if dest.exists() or not shared.exists():
            return 0
        try:
            data = json.loads(shared.read_text())
            if not isinstance(data, dict) or not isinstance(data.get("sessions", {}), dict):
                raise ValueError("expected a sessions object")
            rows = data.get("sessions", {})
            if any(not isinstance(row, dict) or not row.get("repo") for row in rows.values()):
                raise ValueError("session records must identify their repo")
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"Cannot migrate session registry {shared}: {exc}") from exc
        mine = {sid: row for sid, row in rows.items() if row.get("repo") == repo}
        if not mine:
            return 0
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        file_state.atomic_write(dest, {"sessions": mine, "updated_at": now})
        rest = {sid: row for sid, row in rows.items() if sid not in mine}
        if rest:
            file_state.atomic_write(shared, {**data, "sessions": rest, "updated_at": now})
        else:
            shared.unlink()
        return len(mine)


# ---------------------------------------------------------------------------
# Session Manager
# ---------------------------------------------------------------------------


def _make_session_id(role: AgentRole, repo: str, index: int = 0) -> str:
    safe_repo = repo.replace("/", "__")
    return f"sh_{role.value}_{safe_repo}_{index}"


def _make_cosolver_session_id(repo: str, issue_number: int) -> str:
    """Per-issue cosolver session id. Stable across restarts so that a
    follow-up delegation for the same issue reuses the same session — and
    therefore the same host workspace and the same conversation context, which
    base_runner keys off this id. The agent's git checkout is NOT part of that:
    it lives in the container, so it only survives for as long as the container
    does (a follow-up delegation to a live cosolver, not a restart)."""
    safe_repo = repo.replace("/", "__")
    return f"sh_cosolver_{safe_repo}__issue{int(issue_number)}"


def _make_swe_agent_session_id(repo: str) -> str:
    """Ephemeral per-task swe-agent session id. Unique per delegation (millisecond
    timestamp) — swe-agents are not reused, so each small task gets a fresh one."""
    safe_repo = repo.replace("/", "__")
    return f"sh_swe_{safe_repo}__{int(time.time() * 1000)}"


class SessionManager:
    """
    Routes triggers to repo-scoped agent sessions.

    Routing rules (simplified from issue-scoped model):
      - ALL poller triggers go to the configured main role for the repo
        (main session handles all issues, decides what to do)
      - Cosolver triggers go to an available cosolver
        (cosolvers receive work via the main session's outbox, not directly from GitHub)

    In practice the poller sends everything to the main session.
    The main session creates cosolvers via the outbox protocol when needed.
    """

    def __init__(
        self,
        agent_role: str = "coadvisor",
        agent_role_config: str = "default.yaml",
        execution_environment: str = "default",
        registry: Optional[SessionRegistry] = None,
        *,
        max_cosolvers: int,
        max_swe_agents: int = 4,
        transcripts_enabled: bool = False,
    ):
        self.agent_role = agent_role
        #: Off by default so constructing a manager — in tests, or anywhere that is
        #: not the daemon — never reaches GitHub. The daemon passes its role
        #: config's `transcripts` setting.
        self.transcripts_enabled = transcripts_enabled
        self.main_role = self._parse_agent_role(agent_role)
        self.agent_role_config = agent_role_config
        self.execution_environment = execution_environment
        self.registry = registry or SessionRegistry()
        self.max_cosolvers = max_cosolvers
        self.max_swe_agents = max_swe_agents

    def _open_transcript_at_launch(self, session: AgentSession) -> None:
        """Publish the transcript now for roles that should have one from launch.

        Whatever launched the session — a mention, a new issue, a discussion
        comment, a heartbeat — someone may go looking for the transcript right
        away, and the periodic refresh could otherwise leave them waiting up to a
        full interval. Never raises: a launch must not fail over observability.
        """
        if not self.transcripts_enabled:
            return
        try:
            from sciencehands.app import transcript

            if session.role.value in transcript.OPEN_AT_LAUNCH_ROLES:
                transcript.publish(session.session_id, session)
        except Exception as e:
            print(f"[transcript] {session.session_id}: open at launch failed ({e})")

    @staticmethod
    def _parse_agent_role(role: str) -> AgentRole:
        if role == "default":
            return AgentRole.DEFAULT
        return AgentRole(role)

    def _main_session_id(self, repo: str) -> str:
        # For cosolver-as-main, index 0 is the designated coordinator session id.
        return _make_session_id(self.main_role, repo, index=0)

    def route_trigger(self, trigger: Trigger) -> RoutingDecision:
        """
        Route a trigger to the appropriate session.

        Simple rule: everything goes to the configured main session.
        The main session decides when to spin up cosolvers via outbox actions.
        """
        decision = RoutingDecision()
        repo = trigger.repo

        existing = self.registry.find_main(
            repo=repo,
            role=self.main_role,
            preferred_session_id=self._main_session_id(repo),
        )

        if existing:
            decision.targets.append(
                RoutingTarget(session=existing, trigger=trigger, action="send")
            )
        else:
            session_id = self._main_session_id(repo)
            prior = self.registry.get_by_id(session_id)
            if prior is not None:
                _check_relaunch(prior, control.read_control(repo))
                decision.targets.append(
                    RoutingTarget(session=prior, trigger=trigger, action="create_and_send")
                )
                return decision
            # Create a new main session for this repo.
            session = AgentSession(
                session_id=session_id,
                role=self.main_role,
                repo=repo,
                role_config=self.agent_role_config,
                execution_environment=self.execution_environment,
                tmux_session_name=self._main_session_id(repo),
            )
            decision.targets.append(
                RoutingTarget(
                    session=session, trigger=trigger, action="create_and_send"
                )
            )

        return decision

    def route_to_cosolver(
        self,
        trigger: Trigger,
        identity: Optional[str] = None,
        identity_class: Optional[str] = None,
    ) -> RoutingDecision:
        """
        Route a trigger to the cosolver dedicated to (trigger.repo, trigger.number).

        - If a cosolver already exists for that issue, send the new trigger to
          its inbox; the runner reads inbox triggers serially, so this safely
          enqueues work even when the cosolver is currently RUNNING (its Identity
          is kept — a re-delegation for the same Issue is the same instance).
        - Otherwise, create a fresh cosolver for that issue, tagged with ``identity``
          (the team Role it embodies; None for a generic cosolver), subject to the
          per-repo ``max_cosolvers`` cap (from the role config YAML).
        """
        decision = RoutingDecision()
        repo = trigger.repo

        # Coerce trigger.number — actions.py builds synthetic triggers whose
        # number field can arrive as a string ("13") parsed out of issue_url.
        raw_number = trigger.number
        if raw_number is None or raw_number == "":
            decision.rejected_reason = (
                "Cosolver tasks must be tied to a GitHub Issue, but the "
                "trigger has no issue number."
            )
            return decision
        try:
            issue_number = int(raw_number)
        except (TypeError, ValueError):
            decision.rejected_reason = (
                f"Cosolver trigger has invalid issue number: {raw_number!r}"
            )
            return decision

        # 1) Reuse the LIVE cosolver dedicated to this exact (repo, issue): enqueue
        #    the new trigger to its inbox (runner reads inbox triggers serially).
        existing = self.registry.find_cosolver_for_issue(repo, issue_number)
        if existing:
            decision.targets.append(
                RoutingTarget(session=existing, trigger=trigger, action="send")
            )
            return decision

        # 2) A prior cosolver for this issue relaunches in its stable workspace:
        #    as a resume after an operator stop, or as fresh work after it was
        #    retired (issue close, close_session, reset). A crash alone is not
        #    relaunch authorization. Carry the prior Identity forward when a
        #    delegation omits one.
        session_id = _make_cosolver_session_id(repo, issue_number)
        prior = self.registry.get_by_id(session_id)
        if prior is not None:
            state = control.read_control(repo)
            _check_relaunch(prior, state)
            try:
                self.check_session_capacity(prior)
            except SessionHeld as exc:
                if session_id in state.stopped_sessions:
                    raise
                decision.rejected_reason = str(exc)
                return decision
            was = prior.status.value
            prior.identity = identity or prior.identity
            prior.identity_class = identity_class or prior.identity_class
            _dbg(
                f"resuming cosolver {session_id} for issue #{issue_number} "
                f"(identity={prior.identity!r}, was {was})"
            )
            decision.targets.append(
                RoutingTarget(session=prior, trigger=trigger, action="create_and_send")
            )
            return decision

        # 3) Truly new Issue — respect the per-repo cap on live cosolver containers
        #    (any non-STOPPED/CRASHED counts).
        live = self.registry.find_cosolvers(repo)
        if len(live) >= self.max_cosolvers:
            decision.rejected_reason = (
                f"cosolver limit ({self.max_cosolvers}) reached for {repo}; "
                f"cannot spawn one for issue #{issue_number}"
            )
            return decision

        # 4) Create the new per-issue cosolver.
        session = AgentSession(
            session_id=session_id,
            role=AgentRole.COSOLVER,
            repo=repo,
            role_config=self.agent_role_config,
            execution_environment=self.execution_environment,
            tmux_session_name=session_id,
            issue_number=issue_number,
            identity=identity,
            identity_class=identity_class,
        )
        decision.targets.append(
            RoutingTarget(session=session, trigger=trigger, action="create_and_send")
        )
        return decision

    def route_to_swe_agent(self, trigger: Trigger) -> RoutingDecision:
        """Create a fresh ephemeral swe-agent for a small, non-scientific task.

        Unlike cosolvers, swe-agents are not reused: each delegation spawns a new
        one (one task per agent), subject to the per-repo ``max_swe_agents`` cap.
        The task may optionally be tied to an Issue (``trigger.number``); it is
        not required.
        """
        decision = RoutingDecision()
        repo = trigger.repo

        live = self.registry.find_swe_agents(repo)
        if len(live) >= self.max_swe_agents:
            decision.rejected_reason = (
                f"swe-agent limit ({self.max_swe_agents}) reached for {repo}; "
                f"cannot spawn another right now"
            )
            return decision

        issue_number: Optional[int] = None
        raw_number = trigger.number
        if raw_number not in (None, ""):
            try:
                issue_number = int(raw_number)
            except (TypeError, ValueError):
                issue_number = None

        session_id = _make_swe_agent_session_id(repo)
        session = AgentSession(
            session_id=session_id,
            role=AgentRole.SWE_AGENT,
            repo=repo,
            role_config=self.agent_role_config,
            execution_environment=self.execution_environment,
            tmux_session_name=session_id,
            issue_number=issue_number,
        )
        decision.targets.append(
            RoutingTarget(session=session, trigger=trigger, action="create_and_send")
        )
        return decision

    # ----- lifecycle -----

    def check_session_capacity(self, session: AgentSession) -> None:
        if session.role is AgentRole.COSOLVER:
            limit = self.max_cosolvers
        elif session.role is AgentRole.SWE_AGENT:
            limit = self.max_swe_agents
        else:
            return
        active = sum(
            s.repo == session.repo
            and s.role is session.role
            and s.session_id != session.session_id
            and s.status not in (SessionStatus.STOPPED, SessionStatus.CRASHED)
            for s in self.registry.sessions.values()
        )
        if active >= limit:
            raise SessionHeld(
                f"{session.role.value} limit ({limit}) reached for {session.repo}; "
                f"{session.session_id} awaits capacity"
            )

    def start_session(
        self,
        session: AgentSession,
        runner_script: str,
        extra_env: Optional[Dict[str, str]] = None,
    ) -> None:
        from sciencehands.app import control

        with control.lifecycle_lock(session.repo):
            state = control.read_control(session.repo)
            if (
                state.is_held(session.issue_number, session_id=session.session_id)
                or session.session_id in state.pending_stops
            ):
                raise SessionHeld(f"{session.session_id} is held; launch remains pending")
            self.check_session_capacity(session)
            session.workspace_dir = str(run_root() / session.session_id)
            if session_is_live(session):
                raise RuntimeError(f"{session.session_id} has live resources; stop it before relaunching")
            self._start_session(session, runner_script, extra_env)
            control.clear_resume_record(session.repo, [session.session_id])

    def _start_session(
        self, session: AgentSession, runner_script: str, extra_env: Optional[Dict[str, str]]
    ) -> None:
        ws_dir = str(run_root() / session.session_id)
        os.makedirs(ws_dir, exist_ok=True)
        session.workspace_dir = ws_dir
        
        # Fold the outgoing runner's final usage.json into the session's durable
        # banked totals before it's wiped below — otherwise a restart (including
        # resuming the same (repo, issue) cosolver) would lose already-spent cost.
        _bank_usage_snapshot(session, ws_dir)

        # Workspace dirs are reused across daemon restarts (session_ids are
        # stable). Clear snapshots written by a prior runner so the daemon's
        # rollup doesn't show stale tokens/status while this fresh runner is
        # still inside its first conversation.run(). runner.log is included
        # so each launch starts a fresh log — the prior crash's tail was
        # already surfaced via reconcile_tmux.
        # Keep runner.lock's inode; STARTING covers the gap before ownership.
        for stale in (
            "usage.json", "status.json", "usage.json.tmp", "runner.log", "runner.exit"
        ):
            try:
                (Path(ws_dir) / stale).unlink()
            except FileNotFoundError:
                pass
            except OSError as e:
                raise RuntimeError(f"Cannot clear stale {stale} in {ws_dir}: {e}") from e

        launcher_path = os.path.join(ws_dir, "launch.sh")

        # Everything a runner reads has to be named here. tmux starts a new session
        # with the environment of the tmux *server*, and a server someone already
        # had open never saw the daemon's variables — so a setting left off this
        # list reaches the runner only when the daemon happened to start tmux
        # itself. Which settings runners read is recorded once, in
        # sciencehands/settings.py; GITHUB_TOKEN is derived from GH_TOKEN, and the
        # rest are process basics.
        env_keys = [
            *runner_env_keys(session.role.value),
            "GITHUB_TOKEN",
            # Not a setting the runner reads — a record of which settings the
            # daemon holds pinned from its own shell, so `resume` can tell an
            # operator whether a settings-file edit can possibly take effect.
            SHELL_PINNED_ENV,
            "SANDBOX_VOLUMES",
            "PATH",
            "HOME",
            "USER",
        ]
        # Re-read the settings files rather than copying the daemon's environment
        # verbatim. The daemon owns a terminal for hours and its environment is
        # frozen at start, so without this a `stop` -> edit settings -> `resume`
        # silently relaunches on the old values. Settings the operator exported
        # in the shell that started the daemon still win; see settings.runner_env.
        resolved_env = runner_env(env_keys)
        # Runtime paths belong to this daemon, even if settings files change or
        # --session-registry overrides the environment.
        resolved_env["SCIENCEHANDS_RUN_ROOT"] = str(run_root())
        resolved_env["SCIENCEHANDS_SESSION_REGISTRY"] = str(self.registry.path)
        from sciencehands.app import control

        resolved_env["SCIENCEHANDS_CONTROL_DIR"] = str(control.control_dir())
        for key, value in resolved_env.items():
            was = os.environ.get(key)
            if was is not None and was != value:
                _dbg(f"settings refreshed for {session.session_id}: {key} {was!r} -> {value!r}")
                print(
                    f"[session_manager] {session.session_id}: {key} changed since the "
                    f"daemon started: {was} -> {value}",
                    flush=True,
                )
        env_lines = []
        for key in env_keys:
            val = resolved_env.get(key)
            if val is not None:
                escaped = val.replace("'", "'\\''")
                env_lines.append(f"export {key}='{escaped}'")

        for key, val in (extra_env or {}).items():
            escaped = val.replace("'", "'\\''")
            env_lines.append(f"export {key}='{escaped}'")

        venv = os.environ.get("VIRTUAL_ENV", "")
        venv_activate = f'source "{venv}/bin/activate"' if venv else ""

        runner_dir = os.path.dirname(
            os.path.abspath(
                runner_script.split()[1] if " " in runner_script else runner_script
            )
        )
        package_parent = str(paths.PACKAGE_ROOT.parent)
        pythonpath_line = (
            f'export PYTHONPATH="{package_parent}:{runner_dir}:${{PYTHONPATH:-}}"'
        )

        # Capture everything to runner.log so a fast crash leaves a paper
        # trail (the tmux pane is lost the moment the script exits).
        # Also: we intentionally do NOT let `set -e` tear the launcher down
        # the instant the runner exits — we want to record the exit code
        # and hold tmux open with `sleep 3600` so an operator can attach
        # and inspect. Use `${{PIPESTATUS[0]}}` to get the runner's real
        # exit code through the `| tee` pipe (otherwise we'd capture tee's).
        # tmux rewrites some characters in session names, so sanitize before the
        # launcher prints the name: otherwise its `tmux attach -t` hint is wrong.
        session.tmux_session_name = sanitize_tmux_name(session.tmux_session_name)
        launcher_content = f"""#!/usr/bin/env bash
set -uo pipefail
cd "{ws_dir}"
LOG="{ws_dir}/runner.log"

# --- Environment ---
{chr(10).join(env_lines)}
{pythonpath_line}

# --- Virtualenv ---
{venv_activate}

# --- Run ---
{{
  echo "[launcher] starting agent at $(date -u +%FT%TZ)"
  echo "[launcher] python: $(which python)"
  echo "[launcher] cwd: $(pwd)"
  echo "[launcher] tmux: {session.tmux_session_name}"
}} | tee -a "$LOG"

set +e
{runner_script} 2>&1 | tee -a "$LOG"
RC=${{PIPESTATUS[0]}}
set -e
printf '%s\\n' "$RC" > "{ws_dir}/runner.exit"

{{
  echo "[launcher] runner exited with code $RC at $(date -u +%FT%TZ)"
  if [ "$RC" -ne 0 ]; then
    echo "[launcher] --- last 80 lines of runner.log (tail for context) ---"
    tail -n 80 "$LOG"
    echo "[launcher] --- end tail ---"
  fi
  echo "[launcher] sleeping 3600s for debug inspection (tmux attach -t {session.tmux_session_name})"
}} | tee -a "$LOG"
sleep 3600
"""
        with open(launcher_path, "w") as f:
            f.write(launcher_content)
        # Owner-only: it carries GH_TOKEN, LLM_API_KEY, and (for the advisor) its own
        # GitHub token in plain text. It is run as `bash launch.sh`, so it needs no
        # execute bit for anyone else.
        os.chmod(launcher_path, 0o700)

        safe_name = session.tmux_session_name

        # A session that crashed or was stopped can leave its tmux behind: the
        # launcher sleeps an hour after the runner exits so it can be inspected.
        # Starting it again would collide with that name and fail.
        if tmux_session_exists(safe_name):
            _dbg(f"replacing leftover tmux session {safe_name}")
            tmux_kill_session(safe_name)

        tmux_create_session(
            name=safe_name,
            command=f"bash {launcher_path}",
            working_dir=ws_dir,
        )

        session.status = SessionStatus.STARTING
        session.touch()
        self.registry.register(session)
        _dbg(f"started tmux session {safe_name} for {session.role.value}")
        self._open_transcript_at_launch(session)
        _dbg(f"  launcher: {launcher_path}")
        _dbg(f"  debug: tmux attach -t {safe_name}")

    def send_message_to_session(self, session: AgentSession, trigger: Trigger) -> None:
        with control.lifecycle_lock(session.repo):
            self._enqueue_message(session, trigger)

    def _enqueue_message(self, session: AgentSession, trigger: Trigger) -> None:
        if not session.workspace_dir:
            raise RuntimeError(f"{session.session_id} has no inbox workspace")
        inbox_dir = Path(session.workspace_dir) / "inbox"
        inbox_dir.mkdir(parents=True, exist_ok=True)
        msg_file = inbox_dir / f"trigger_{int(time.time() * 1000)}_{uuid.uuid4().hex}.json"
        file_state.atomic_write(msg_file, trigger_to_dict(trigger))
        if not tmux_session_exists(session.tmux_session_name):
            _dbg(f"session {session.session_id} tmux not found — cannot send message")
            session.status = SessionStatus.CRASHED
            session.touch()
            self.registry.save()
            print(f"[inbox] {session.session_id} has no tmux runner; accepted {trigger.key} remains queued")
        else:
            try:
                tmux_send_keys(session.tmux_session_name, "")
            except (subprocess.CalledProcessError, OSError) as exc:
                print(f"[inbox] cannot wake {session.session_id}: {exc}; accepted {trigger.key} remains queued")
        session.last_trigger_key = trigger.key
        session.touch()
        self.registry.save()
        _dbg(f"queued trigger {trigger.key} on session {session.session_id}")

    def queue_trigger(self, session: AgentSession, trigger: Trigger) -> None:
        session.pending_triggers.append(trigger_to_dict(trigger))
        session.touch()
        self.registry.save()
        _dbg(
            f"queued trigger {trigger.key} on {session.session_id} (depth: {len(session.pending_triggers)})"
        )

    def mark_session_status(self, session_id: str, status: SessionStatus) -> None:
        session = self.registry.get_by_id(session_id)
        if session:
            session.status = status
            session.touch()
            self.registry.save()

    def stop_session(self, session_id: str) -> None:
        session = self.registry.get_by_id(session_id)
        if session:
            from sciencehands.app import control

            with control.lifecycle_lock(session.repo):
                self._stop_session(session_id)

    def _stop_session(self, session_id: str) -> None:
        session = self.registry.get_by_id(session_id)
        if session:
            # Reap the detached agent-server container first: killing tmux does
            # not unwind the runner's `with DockerWorkspace(...)` block, so the
            # container must be stopped explicitly or it leaks. The runner wrote
            # its id to <workspace_dir>/container.id.
            previous = read_runner_status(session.workspace_dir) or {}
            try:
                self._stop_session_container(session)
            finally:
                tmux_kill_session(session.tmux_session_name)
            deadline = time.monotonic() + 10
            while session_runner_alive(session) and time.monotonic() < deadline:
                time.sleep(0.1)
            self._stop_session_container(session)
            if session_is_live(session):
                raise RuntimeError(f"Teardown incomplete for {session_id}: runner or container still exists")
            session.status = SessionStatus.STOPPED
            session.touch()
            self.registry.save()
            write_terminal_status(
                session.workspace_dir, SessionStatus.STOPPED,
                "session stopped by manager" + (
                    f"; previous crash: {previous.get('detail', '')}"
                    if previous.get("status") == "crashed" else ""
                ),
            )
            _dbg(f"stopped session {session_id}")

    @staticmethod
    def _stop_session_container(session: AgentSession) -> None:
        """Stop the session's Docker container if the runner recorded its id."""
        for container_id in session_container_ids(session):
            docker_stop_container(container_id)

    def handle_issue_closed(
        self, repo: str, issue_number: int, issue_url: str = ""
    ) -> bool:
        """Stop the cosolver dedicated to a closed Issue and notify the coadvisor.

        Returns True if a cosolver was stopped. No-op (False) when no cosolver is
        working that Issue — periodic roster upkeep covers that case, so there is
        nothing to tear down and no need to page the coadvisor.
        """
        # Retirement revokes any hard-stop resume record for this issue's
        # sessions, including ones already STOPPED by `stop --issue N`.
        control.clear_resume_record(repo, [
            _make_cosolver_session_id(repo, issue_number),
            *(
                s.session_id for s in self.registry.sessions.values()
                if s.repo == repo and s.issue_number == issue_number
                and s.role in (AgentRole.COSOLVER, AgentRole.SWE_AGENT)
            ),
        ])
        cosolver = self.registry.find_cosolver_for_issue(repo, issue_number)
        if not cosolver:
            return False

        who = cosolver.identity or cosolver.session_id
        # Stop first so it can't keep working an Issue the humans consider done;
        # stop_session also reaps the detached container.
        self.stop_session(cosolver.session_id)
        _dbg(f"issue #{issue_number} closed — stopped cosolver {cosolver.session_id}")

        coadvisor = self.registry.find_main(repo, self.main_role)
        if not coadvisor:
            _dbg(f"no coadvisor for {repo} to notify about closed issue #{issue_number}")
            return True

        trigger = Trigger(
            kind="issue_closed",
            url=issue_url,
            title=f"Issue #{issue_number} closed",
            body=(
                f"Issue #{issue_number} was closed on GitHub, so its cosolver "
                f"(**{who}**) has been stopped and its container released.\n\n"
                "Please confirm the work is properly wrapped up:\n"
                "- Check whether its branch/PR still needs to be opened, merged, or closed.\n"
                "- Update the team roster so this Issue is no longer listed as active "
                "work for that Identity.\n"
                "- If the Issue was closed prematurely and work should continue, say so "
                "and re-delegate a fresh agent."
            ),
            actor=f"daemon:issue_closed:{issue_number}",
            key=f"issue_closed_{repo}_{issue_number}",
            repo=repo,
            number=issue_number,
        )
        self.send_message_to_session(coadvisor, trigger)
        _dbg(f"notified coadvisor {coadvisor.session_id} of closed issue #{issue_number}")
        return True

    def notify_coadvisor_of_crashes(self, crashed: List[AgentSession]) -> None:
        """Send the repo's coadvisor a `session_crashed` trigger for each crashed
        sub-agent, with the Issue ref and a runner-log tail, so it can update the
        Issue and re-plan/re-delegate. Skips crashed coadvisors and repos with no
        live coadvisor (logged only)."""
        for s in crashed:
            if s.role == self.main_role:
                # Nothing to notify — the notifier itself is gone. Operator-facing.
                _dbg(f"coadvisor session {s.session_id} CRASHED — cannot self-notify")
                continue
            coadvisor = self.registry.find_main(s.repo, self.main_role)
            if not coadvisor:
                _dbg(
                    f"{s.role.value} {s.session_id} CRASHED but no coadvisor for "
                    f"{s.repo} to notify"
                )
                continue

            issue_ref = f"#{s.issue_number}" if s.issue_number is not None else "(no Issue)"
            tail = runner_log_tail(s.workspace_dir)
            body_parts = [
                f"⚠️ The **{s.role.value}** `{s.session_id}` working on Issue "
                f"{issue_ref} crashed mid-task and is no longer running.",
                "",
                "Its Issue was likely left without a final update, so the human "
                "owner is in the dark. Please:",
                f"- Post a brief status comment on Issue {issue_ref} letting the "
                "owner know work was interrupted, and",
                "- Decide whether to re-delegate the task (a fresh agent), adjust "
                "the plan, or ask the owner how to proceed.",
            ]
            if tail:
                body_parts += [
                    "",
                    "Last lines of its runner log (post-mortem context):",
                    "```",
                    tail,
                    "```",
                ]
            trigger = Trigger(
                kind="session_crashed",
                url="",
                title=f"{s.role.value} crashed: {s.session_id}",
                body="\n".join(body_parts),
                actor=f"daemon:{s.session_id}",
                key=f"crash_{s.session_id}_{int(time.time() * 1000)}",
                repo=s.repo,
                number=s.issue_number,
            )
            self.send_message_to_session(coadvisor, trigger)
            _dbg(
                f"notified coadvisor {coadvisor.session_id} of crashed "
                f"{s.role.value} {s.session_id}"
            )

    def get_session_status_report(self) -> str:
        lines = ["ScienceHands Session Status:"]
        for s in sorted(self.registry.sessions.values(), key=lambda x: x.created_at):
            tmux_alive = tmux_session_exists(s.tmux_session_name)
            lines.append(
                f"  {s.session_id}: role={s.role.value} "
                f"status={s.status.value} "
                f"tmux={'alive' if tmux_alive else 'dead'} "
                f"pending={len(s.pending_triggers)}"
            )
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def trigger_to_dict(t: Trigger) -> Dict[str, Any]:
    return {
        "kind": t.kind,
        "url": t.url,
        "title": t.title,
        "body": t.body,
        "actor": t.actor,
        "key": t.key,
        "repo": t.repo,
        "number": t.number,
        "discussion_comment_id": t.discussion_comment_id,
        "review_comment_id": t.review_comment_id,
        "is_user_mention": t.is_user_mention,
    }


def trigger_from_dict(d: Dict[str, Any]) -> Trigger:
    return Trigger(
        kind=d["kind"],
        url=d["url"],
        title=d["title"],
        body=d.get("body"),
        actor=d.get("actor"),
        key=d["key"],
        repo=d["repo"],
        number=d.get("number"),
        discussion_comment_id=d.get("discussion_comment_id"),
        review_comment_id=d.get("review_comment_id"),
        is_user_mention=d.get("is_user_mention", False),
    )
