"""Team-management heartbeat scheduling for the ScienceHands daemon.

The daemon fires a periodic ``team_heartbeat`` trigger to the coadvisor so it
can assess how the repository has changed and reconcile the team roster and
pinned discussion in one batch (instead of a PR per cosolver event). The first
beat lands ``time_to_first_heartbeat_minutes`` after startup; after each beat
the coadvisor chooses the delay to the next one via the
``schedule_next_heartbeat`` outbox action, which the daemon snaps onto the
configured ``[min, max]`` hour grid (see ``HeartbeatConfig``).

Scheduling state lives under ``state["heartbeat"]`` in the persisted poller
state, so cadence survives daemon restarts. This module owns the small amount
of heartbeat logic that would otherwise crowd ``app.py``.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from sciencehands.app import transcript
from sciencehands.app.cost_tracker import update_cost_tracker_comment
from sciencehands.app.data_models import SessionStatus, Trigger
from sciencehands.app.session_manager import SessionManager, read_runner_status


# Defaults used when a team-management role omits the heartbeat keys (e.g. a
# non-coadvisor main role that never fires heartbeats). The coadvisor config
# ships explicit values; these just keep loading from failing elsewhere.
_DEFAULT_FIRST_HEARTBEAT_MINUTES = 30.0
_DEFAULT_HEARTBEAT_MIN_HOURS = 0.5
_DEFAULT_HEARTBEAT_MAX_HOURS = 6.0
_DEFAULT_HEARTBEAT_STEP_HOURS = 0.5
_DEFAULT_HEARTBEAT_BODY_TEMPLATE = "team_management_heartbeat.aa.j2"
_HEARTBEAT_BODY_TEMPLATES = {"team_management_heartbeat.aa.j2"}


@dataclass(frozen=True)
class HeartbeatConfig:
    """Resolved, validated heartbeat cadence settings from a role config.

    Two modes:
      - ``dynamic``: the coadvisor picks the delay to its next heartbeat (via the
        ``schedule_next_heartbeat`` tool); ``snap_hours`` coerces that request
        onto the ``[min_hours, max_hours]`` grid. ``max_hours`` is the fallback
        if it never schedules one.
      - ``static``: the daemon always reschedules at a fixed
        ``static_interval_hours``; the coadvisor's scheduling requests are ignored.
    """

    first_minutes: float
    min_hours: float
    max_hours: float
    step_hours: float
    mode: str = "dynamic"
    static_interval_hours: float = 2.0
    body_template: str = _DEFAULT_HEARTBEAT_BODY_TEMPLATE

    @property
    def is_static(self) -> bool:
        return self.mode == "static"

    def snap_hours(self, hours: Any) -> float:
        """Clamp ``hours`` to ``[min_hours, max_hours]`` and round to the nearest
        ``step_hours`` increment. Non-numeric input falls back to ``max_hours``
        (the conservative 'quiet' cadence)."""
        try:
            h = float(hours)
        except (TypeError, ValueError):
            return self.max_hours
        h = max(self.min_hours, min(self.max_hours, h))
        steps = round((h - self.min_hours) / self.step_hours)
        snapped = self.min_hours + steps * self.step_hours
        return max(self.min_hours, min(self.max_hours, snapped))

    def fallback_interval_hours(self) -> float:
        """Hours to schedule the next beat when the daemon picks the cadence:
        the fixed interval in static mode, or ``max_hours`` (the dynamic-mode
        fallback used until the coadvisor reschedules)."""
        return self.static_interval_hours if self.is_static else self.max_hours


def load_heartbeat_config(
    role_config: Dict[str, Any], source_path: Path
) -> HeartbeatConfig:
    """Read and validate the team-management heartbeat keys from a role config.

    All keys are optional (defaults applied when absent), but any present value
    must be numeric/valid and in range, else ``SystemExit`` with a pointer to the
    file. Validates: ``first >= 0``, ``min > 0``, ``max >= min``,
    ``0 < step <= (max - min)`` (or ``step > 0`` when ``min == max``),
    ``heartbeat_mode in {dynamic, static}``, and ``static_interval > 0``.
    """

    def _num(key: str, default: float) -> float:
        if key not in role_config:
            return default
        raw = role_config[key]
        try:
            return float(raw)
        except (TypeError, ValueError):
            raise SystemExit(f"'{key}' in {source_path} is not a number: {raw!r}")

    first = _num("time_to_first_heartbeat_minutes", _DEFAULT_FIRST_HEARTBEAT_MINUTES)
    lo = _num("heartbeat_interval_min_hours", _DEFAULT_HEARTBEAT_MIN_HOURS)
    hi = _num("heartbeat_interval_max_hours", _DEFAULT_HEARTBEAT_MAX_HOURS)
    step = _num("heartbeat_interval_step_hours", _DEFAULT_HEARTBEAT_STEP_HOURS)
    mode = str(role_config.get("heartbeat_mode", "dynamic")).strip().lower()
    static_interval = _num("heartbeat_static_interval_hours", 2.0)
    body_template = str(
        role_config.get("heartbeat_body_template", _DEFAULT_HEARTBEAT_BODY_TEMPLATE)
    ).strip()

    if first < 0:
        raise SystemExit(
            f"'time_to_first_heartbeat_minutes' must be >= 0 (got {first}) in {source_path}"
        )
    if lo <= 0:
        raise SystemExit(
            f"'heartbeat_interval_min_hours' must be > 0 (got {lo}) in {source_path}"
        )
    if hi < lo:
        raise SystemExit(
            f"'heartbeat_interval_max_hours' ({hi}) must be >= "
            f"'heartbeat_interval_min_hours' ({lo}) in {source_path}"
        )
    if step <= 0 or (hi > lo and step > (hi - lo)):
        raise SystemExit(
            f"'heartbeat_interval_step_hours' ({step}) must be > 0 and no larger "
            f"than the interval range ({hi - lo}) in {source_path}"
        )
    if mode not in ("dynamic", "static"):
        raise SystemExit(
            f"'heartbeat_mode' in {source_path} must be 'dynamic' or 'static' "
            f"(got {mode!r})"
        )
    if static_interval <= 0:
        raise SystemExit(
            f"'heartbeat_static_interval_hours' must be > 0 (got {static_interval}) "
            f"in {source_path}"
        )
    if body_template not in _HEARTBEAT_BODY_TEMPLATES:
        allowed = ", ".join(sorted(_HEARTBEAT_BODY_TEMPLATES))
        raise SystemExit(
            f"'heartbeat_body_template' in {source_path} must be one of {allowed} "
            f"(got {body_template!r})"
        )
    return HeartbeatConfig(
        first_minutes=first,
        min_hours=lo,
        max_hours=hi,
        step_hours=step,
        mode=mode,
        static_interval_hours=static_interval,
        body_template=body_template,
    )


def _is_transcript(item: dict) -> bool:
    """Whether a GitHub issue/PR payload carries the transcript label."""
    return any(
        (lbl or {}).get("name", "").lower() == transcript.LABEL
        for lbl in (item.get("labels") or [])
    )


def build_activity_digest(
    gh: Any, repo: str, since_iso: str, *, max_items: int = 20
) -> str:
    """Best-effort summary of how ``repo`` changed since ``since_iso`` (ISO-8601).

    Uses ``since``-filtered REST queries so the coadvisor can judge how much
    happened in the window. ``gh`` is duck-typed (a ``GitHubClient`` with
    ``.get(path, params)``) to avoid a circular import with ``app``. Never
    raises — returns a short note instead so a query failure can't break the
    heartbeat.
    """
    if "/" not in repo:
        return "(activity digest unavailable: bad repo slug)"
    owner, name = repo.split("/", 1)
    lines: list[str] = []

    try:
        # The REST /issues endpoint returns issues AND PRs updated since the
        # window start (state=all catches closes/merges too).
        items = (
            gh.get(
                f"/repos/{owner}/{name}/issues",
                params={"since": since_iso, "state": "all", "per_page": 50},
            )
            or []
        )
        # Transcript issues are machine-written and update constantly, so they
        # would dominate the digest and feed an agent its own conversation log
        # back as repo activity. The label is what excludes them.
        items = [i for i in items if not _is_transcript(i)]
        issues = [i for i in items if "pull_request" not in i]
        prs = [i for i in items if "pull_request" in i]
        if issues:
            lines.append(f"Issues updated ({len(issues)}):")
            for i in issues[:max_items]:
                lines.append(
                    f"  - #{i.get('number')} [{i.get('state')}] "
                    f"{(i.get('title') or '')[:80]}"
                )
        if prs:
            lines.append(f"Pull requests updated ({len(prs)}):")
            for p in prs[:max_items]:
                lines.append(
                    f"  - #{p.get('number')} [{p.get('state')}] "
                    f"{(p.get('title') or '')[:80]}"
                )
    except Exception as e:  # noqa: BLE001 - digest is best-effort
        lines.append(f"(could not list updated issues/PRs: {e})")

    try:
        commits = (
            gh.get(
                f"/repos/{owner}/{name}/commits",
                params={"since": since_iso, "per_page": 30},
            )
            or []
        )
        if commits:
            lines.append(f"Commits on the default branch ({len(commits)}):")
            for c in commits[:max_items]:
                first_line = (c.get("commit", {}).get("message", "") or "").splitlines()
                msg = first_line[0][:80] if first_line else ""
                lines.append(f"  - {(c.get('sha') or '')[:7]} {msg}")
    except Exception as e:  # noqa: BLE001 - digest is best-effort
        lines.append(f"(could not list commits: {e})")

    if not lines:
        return "No tracked repo activity since the last heartbeat."
    return "\n".join(lines)


def _render_prompt(relpath: str, **context: Any) -> str:
    """Render a prompt template from the packaged ``agents/prompts/`` tree.

    The trigger-body text lives with the other prompts (``.j2``) rather than
    inline here, so it can be edited/reviewed alongside them. ``trim_blocks`` /
    ``lstrip_blocks`` keep control tags (``{% %}``) from adding stray lines.
    """
    import jinja2
    from importlib.resources import files

    prompts_dir = Path(str(files("sciencehands"))) / "agents" / "prompts"
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(prompts_dir)),
        trim_blocks=True,
        lstrip_blocks=True,
    )
    return env.get_template(relpath).render(**context).rstrip("\n")


def _shown_status(session) -> str:
    """A session's status for the heartbeat roster.

    The registry says only that a runner is up (``running``); the runner's own
    ``status.json`` says whether it is mid-turn or ``idle`` between triggers, which
    is what the coadvisor needs to know.
    """
    status = getattr(session.status, "value", str(session.status))
    if session.status is SessionStatus.RUNNING:
        phase = (read_runner_status(session.workspace_dir) or {}).get("status")
        if phase in ("running", "idle", "paused"):
            return phase
    return status


def _build_heartbeat_body(
    session_mgr: SessionManager,
    repo: str,
    digest: str,
    heartbeat_cfg: HeartbeatConfig,
) -> str:
    """Compose the message handed to the coadvisor on a heartbeat: the heartbeat
    STATE (non-crashed Identity instances + activity digest) plus the full
    heartbeat PROTOCOL.

    The body template lives in ``agents/prompts/coadvisor/``; this function
    computes the data (Identities → their Issues/statuses, the active generic-cosolver
    count) and the mode (``static``/``dynamic`` + fixed interval), then renders it.
    The protocol travels with the trigger — delivered on the beat rather than kept
    in the coadvisor's standing system prompt. The mode-specific step 5 matches the
    tool surface: in static mode ``schedule_next_heartbeat`` isn't registered, and
    the body says there's no scheduling action to take.
    """
    cosolvers = session_mgr.registry.find_cosolvers(
        repo, include_stopped=True, include_crashed=True
    )
    # Group identity-bearing instances by their Role (Identity); generic
    # cosolvers (identity is None) are NOT team members and never get a roster row.
    by_identity: dict[str, list] = {}
    generic: list = []
    for s in cosolvers:
        if s.identity:
            by_identity.setdefault(s.identity, []).append(s)
        elif s.status not in (SessionStatus.STOPPED, SessionStatus.CRASHED):
            generic.append(s)

    identities: list[dict[str, str]] = []
    for identity in sorted(by_identity):
        insts = sorted(by_identity[identity], key=lambda c: c.issue_number or 0)
        issues = ", ".join(
            f"#{s.issue_number}" if s.issue_number else "(no issue)" for s in insts
        )
        statuses = ", ".join(_shown_status(s) for s in insts)
        identities.append(
            {"identity": identity, "issues": issues, "statuses": statuses}
        )

    return _render_prompt(
        f"coadvisor/{heartbeat_cfg.body_template}",
        identities=identities,
        generic_count=len(generic),
        digest=digest,
        heartbeat_mode="static" if heartbeat_cfg.is_static else "dynamic",
        heartbeat_static_interval_hours=heartbeat_cfg.fallback_interval_hours(),
    )


def maybe_build_heartbeat_trigger(
    state: dict,
    session_mgr: SessionManager,
    repo: str,
    heartbeat_cfg: HeartbeatConfig,
    gh: Any = None,
    dry_run: bool = False,
) -> Optional[Trigger]:
    """Return a ``team_heartbeat`` Trigger when one is due, else ``None``.

    On firing, reschedule the next beat at the daemon-picked fallback cadence
    (``fallback_interval_hours``: the fixed interval in static mode, or
    ``max_hours`` in dynamic mode, which the coadvisor overrides via the
    ``schedule_next_heartbeat`` outbox action). ``gh`` (optional) is used to build
    the activity digest for the window since the last beat.
    """
    hb = state.setdefault("heartbeat", {})
    now = time.time()
    next_at = hb.get("next_at")
    if next_at is None:
        hb["next_at"] = now + heartbeat_cfg.first_minutes * 60.0
        hb.setdefault("window_start_at", now)
        return None
    if now < next_at:
        return None

    # Activity window = [previous window start, now]; then reset for the next one.
    window_start = hb.get("window_start_at", now - heartbeat_cfg.max_hours * 3600.0)
    since_iso = datetime.fromtimestamp(window_start, tz=timezone.utc).isoformat()
    digest = (
        build_activity_digest(gh, repo, since_iso)
        if gh is not None
        else "(activity digest unavailable: no GitHub client)"
    )

    hb["next_at"] = now + heartbeat_cfg.fallback_interval_hours() * 3600.0
    hb["last_fired_at"] = now
    hb["window_start_at"] = now

    # Deterministic, LLM-free: refresh the cost-tracker Discussion comment on
    # every beat, independent of what (if anything) the coadvisor does with it.
    if gh is not None and not dry_run:
        update_cost_tracker_comment(gh, session_mgr, repo, state)

    return Trigger(
        kind="team_heartbeat",
        url="",
        title="Team-management heartbeat",
        body=_build_heartbeat_body(session_mgr, repo, digest, heartbeat_cfg),
        actor="daemon:heartbeat",
        key=f"team_heartbeat_{int(now)}",
        repo=repo,
        number=None,
    )


def apply_next_heartbeat(
    state: dict, heartbeat_cfg: HeartbeatConfig, hours: object
) -> Optional[float]:
    """Apply the coadvisor's requested next-heartbeat delay (dynamic mode only).

    In dynamic mode: snap ``hours`` onto the configured grid, set the next beat to
    ``now + snapped``, and return the snapped hours. In static mode the cadence is
    daemon-controlled, so the request is ignored and ``None`` is returned (the
    caller logs it).
    """
    if heartbeat_cfg.is_static:
        return None
    snapped = heartbeat_cfg.snap_hours(hours)
    state.setdefault("heartbeat", {})["next_at"] = time.time() + snapped * 3600.0
    return snapped
