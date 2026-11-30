#!/usr/bin/env python3
"""The ``sciencehands`` command — start a daemon, and control it from a second terminal.

Installed as a console script by ``[project.scripts]`` in pyproject.toml, so it is
on PATH whenever the project venv is active. ``python -m sciencehands.cli`` works
too, for a checkout that has not been reinstalled.

    sciencehands help                             # this, and `help <command>` for one
    sciencehands init                             # write your settings file
    sciencehands doctor     --repo OWNER/REPO     # check a first run will work
    sciencehands config show                      # what start would use, and why
    sciencehands config set KEY VALUE             # save one setting (`unset KEY` removes it)
    sciencehands start      --repo OWNER/REPO     # the daemon, in this terminal

``start`` replaces ``scripts/run_app.sh``. Settings come from the shell first, then
settings files (see ``sciencehands/settings.py``); flags it does not know itself are
passed to the daemon. ``init`` asks for what a first launch needs and writes it.

``start`` occupies its terminal. The rest talk to that daemon out of band by
writing a small control file the daemon and every agent runner poll (see
``sciencehands/app/control.py``); nothing here attaches to the running process.

    sciencehands pause      --repo OWNER/REPO
    sciencehands stop       --repo OWNER/REPO
    sciencehands resume     --repo OWNER/REPO
    sciencehands status     --repo OWNER/REPO
    sciencehands reset-repo --repo OWNER/REPO   # destructive; prompts first
    sciencehands reset-repo --repo OWNER/REPO --copy-from SRC/REPO  # ...seeded from SRC/REPO
    sciencehands viewer     --port 8765          # for developers

``pause`` is soft: agents finish the step they are on, then hold with their
containers still up, so resuming is instant. ``stop`` is hard: agent activity is
killed now and the containers are reaped. Both are resumable and both keep the
agent's conversation — a resumed agent reloads its history and keeps its host
workspace and issue context. Only ``pause`` is a true continuation, though: the
agent's checkout lives inside the container, so a hard stop discards it (unpushed
work included) and the restarted agent re-clones onto the default branch.

Add ``--issue N`` to ``pause``, ``stop``, or ``resume`` to target just that
Issue's cosolver and leave the rest of the repo running. ``status`` needs no
``--issue`` — it lists every per-issue override it finds.

Use ``reset-conversation --coadvisor`` to select the coadvisor when cosolver
sessions also exist in the repository.

``reset-repo`` tears down every live agent on the repo before it wipes anything
(an agent still pushing is what makes a reset "not take") — including agent
containers Docker is still running that this machine has lost the record of —
holds the repo at ``stopped`` while it works, then puts the run-control mode back
as it found it.

``--repo`` defaults to the last repo started or successfully controlled, except
for ``reset-repo``, which always requires it spelled out.

Every command reads the same settings files, so ``status`` and ``pause`` look in
the registry and control dir the daemon was started with.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sys
from pathlib import Path

from sciencehands import paths, settings
from sciencehands.common import SUPPRESS_EVENTS_ENV
from sciencehands.app.control import (
    RunMode,
    known_repos,
    last_active_repo,
    read_control,
    remember_repo,
    set_mode,
    spool_depth,
)

# What to call an agent that carries no team Identity of its own. Keys are
# `AgentRole` values, spelled as plain strings to keep this module a bare
# registry reader that imports none of the daemon's models.
ROLE_LABELS = {
    "coadvisor": "ScienceHands Coadvisor",
    "cosolver": "ScienceHands Cosolver",
    "swe-agent": "ScienceHands SWE Agent",
    # Stands in for a human research advisor; its persona (e.g. "Alex") is
    # configured, not a roster Identity, so this is what `status` has to print.
    "simulated_research_advisor": "ScienceHands Simulated Research Advisor",
}


def _resolve_repo(explicit: str | None) -> str:
    if explicit:
        if explicit.count("/") != 1 or not all(explicit.split("/")) or any(c.isspace() for c in explicit):
            raise SystemExit(f"--repo must be OWNER/REPO, got {explicit!r}")
        return explicit
    try:
        last = last_active_repo()
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from exc
    if last:
        return last
    repos = known_repos()
    if len(repos) == 1:
        return repos[0]
    if not repos:
        raise SystemExit(
            "--repo is required (no repo has been controlled from this machine yet)."
        )
    return repos[0]


def _remember_repo(repo: str) -> None:
    try:
        remember_repo(repo)
    except OSError as exc:
        raise SystemExit(
            f"Command completed, but could not save the last active repo {repo}: {exc}"
        ) from exc


#: Session statuses that mean a runner may still be writing the conversation
#: store. Matched case-insensitively against the registry's status string.
_LIVE_STATUSES = {"running", "starting", "idle", "busy"}


def _sessions_for(repo: str) -> list[dict]:
    """Read the session registry directly.

    Deliberately a plain JSON read rather than importing SessionRegistry: this
    is a read-only status view and must not construct a SessionManager or emit
    the daemon's session-loading debug chatter.
    """
    path = paths.session_registry_for_reading(repo)
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return []
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Cannot read session registry at {path}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("sessions", {}), dict):
        raise RuntimeError(f"Invalid session registry at {path}")
    return [s for s in (data.get("sessions") or {}).values() if s.get("repo") == repo]


def _resume_swe_session(repo: str, session_id: str) -> int:
    from sciencehands.app import control

    with control.lifecycle_lock(repo):
        sessions = [s for s in _sessions_for(repo) if s.get("session_id") == session_id]
        if len(sessions) != 1:
            raise RuntimeError(f"No tracked session {session_id} for {repo}")
        session = sessions[0]
        if session.get("role") != "swe-agent":
            raise RuntimeError(
                "resume --session-id is only for stopped SWE sessions; use repo/issue resume otherwise"
            )
        if session.get("status") != "stopped":
            raise RuntimeError(f"{session_id} must be stopped before requesting a restart")
        control.request_session_resume(repo, session_id, issue_number=session.get("issue_number"))
    _remember_repo(repo)
    print(f"Restart requested for SWE session {session_id}; waits for available capacity")
    _warn_if_no_daemon(repo, RunMode.RUNNING)
    return 0


def _warn_if_crashed_sessions_need_recovery(repo: str, issue: int | None) -> None:
    state = read_control(repo)
    for session in _sessions_for(repo):
        if issue is not None and session.get("issue_number") != issue:
            continue
        sid = session.get("session_id")
        if (
            not sid or session.get("status") != "crashed"
            or sid in state.stopped_sessions
        ):
            continue
        number = session.get("issue_number")
        scope = f" --issue {number}" if number is not None else ""
        resume = f"sciencehands resume --repo {repo}{scope}"
        if session.get("role") == "swe-agent":
            resume += (
                f"\n  sciencehands resume --repo {repo} "
                f"--session-id {shlex.quote(sid)}"
            )
        print(
            f"\nwarning: {sid} is crashed and has no resume eligibility; "
            "this resume request will not restart it.\n"
            "To authorize recovery:\n"
            f"  sciencehands stop --repo {repo}{scope}\n"
            f"  # Wait for the poller to log: control: stopped {sid}\n"
            f"  {resume}",
            file=sys.stderr,
        )


def _identity_label(session: dict) -> str:
    """What to print in the ``identity`` column for one session.

    ``identity`` is the team-roster Identity (e.g. ``FishSpeciationLiteratureAgent``)
    and only roster-bearing agents have one; the coadvisor and generic cosolvers
    legitimately have none. Printing a bare "-" for those read as missing data, so
    name what the agent is instead. A real Identity always wins, and "-" survives
    only for a role with no label — a registry written by a newer version.
    """
    identity = session.get("identity")
    if identity:
        return str(identity)
    return ROLE_LABELS.get(str(session.get("role") or ""), "-")


def _print_status(repo: str) -> int:
    state = read_control(repo)
    print(f"repo:  {repo}")
    print(f"mode:  {state.mode.value}")
    if state.reset_hold:
        recovery = (
            "clear-sessions" if state.reset_hold.startswith("clear-") else "reset-repo"
        )
        print(
            f"safety hold: {state.reset_hold}; repo remains stopped until "
            f"{recovery} succeeds"
        )
    if state.requested_at:
        who = f" by {state.actor}" if state.actor else ""
        print(f"since: {state.requested_at}{who}")
    if state.note:
        print(f"note:  {state.note}")
    if state.issues:
        print("per-issue overrides:")
        for num, mode in sorted(state.issues.items()):
            print(f"  #{num}: {mode.value}")
    depth = spool_depth(repo)
    if depth:
        print(f"queued while held: {depth} trigger(s), replayed on resume")

    sessions = _sessions_for(repo)
    if not sessions:
        print("sessions: none")
        return 0
    print("sessions:")
    for s in sorted(sessions, key=lambda x: str(x.get("session_id"))):
        issue = s.get("issue_number")
        eff = state.effective(int(issue) if issue is not None else None)
        scope = f"#{issue}" if issue is not None else "repo"
        held = "" if eff is RunMode.RUNNING else f"  <- {eff.value}"
        print(
            f"  {s.get('session_id')}  [{scope}]  status={s.get('status')}"
            f"  identity={_identity_label(s)}{held}"
        )
    return 0


def _confirm(prompt: str) -> bool:
    """Ask for y/N on stdin. Anything but an explicit yes is a no.

    Returns False when stdin is not a TTY (a pipe or CI), so an unattended run
    cannot be silently answered by whatever happens to be on stdin. Use --yes to
    reset non-interactively.
    """
    if not sys.stdin.isatty():
        print(
            "refusing to prompt on a non-interactive stdin; pass --yes to confirm",
            file=sys.stderr,
        )
        return False
    try:
        answer = input(f"{prompt} [y/N] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    return answer in ("y", "yes")


def _reset_repo(
    repo: str,
    assume_yes: bool,
    install_scaffold: bool,
    copy_from: str | None = None,
    copy_ref: str | None = None,
) -> int:
    from sciencehands.app import reset_repo as rr

    try:
        # Before the survey: `gh` would otherwise fall back to the operator's own
        # `gh auth` credentials and preview a reset that runs as someone else.
        source = rr.ensure_token(repo)
        survey = rr.survey(repo)
    except rr.ResetError as e:
        raise SystemExit(str(e))
    except Exception as e:  # GhAppAuthError and friends: a bad key, no install
        raise SystemExit(f"could not authenticate to GitHub: {e}")

    # Fetched before the prompt: an unreadable source must stop the reset before
    # the operator has agreed to anything, let alone before the wipe.
    snapshot = None
    if copy_from:
        try:
            snapshot = rr.fetch_copy_source(copy_from, ref=copy_ref)
        except rr.ResetError as e:
            raise SystemExit(str(e))
    try:
        print(rr.render_survey(survey, copy_from=snapshot))
        print(f"  acting with: {source} credentials")
        print()
        if not assume_yes and not _confirm(f"Reset {repo}?"):
            print("aborted; nothing was changed")
            return 1

        try:
            report = rr.reset_repo(
                repo,
                survey_result=survey,
                install_scaffold=install_scaffold,
                copy_from=snapshot,
            )
        except rr.ResetError as e:
            raise SystemExit(str(e))
    finally:
        if snapshot is not None:
            snapshot.cleanup()
    print()
    print(rr.render_report(repo, report))
    return 0


def _warn_if_no_daemon(repo: str, mode: "RunMode") -> None:
    """Say so when nothing is running to carry out the request just written.

    `pause`/`stop`/`resume` write a control file; who acts on it differs. Runners
    poll it themselves and will hold, but reaping a hard-stopped session and
    relaunching a resumed one are the daemon's jobs. Announcing "picked up within
    ~5s" with no daemon is how an operator ends up looping on a command that
    cannot complete.
    """
    if _daemon_is_running(repo):
        print("  the daemon and its runners pick this up within ~1s and ~5s respectively")
        return

    detail = {
        RunMode.STOPPED: (
            "live runners will hold at their next step, but reaping the container "
            "and the tmux pane is the daemon's job — the session will not be torn "
            "down and its status will not change"
        ),
        RunMode.RUNNING: (
            "nothing will relaunch a stopped session, and queued triggers will not "
            "be replayed"
        ),
        RunMode.PAUSED: (
            "live runners will still hold at their next step, but the session list "
            "will not be updated"
        ),
    }[mode]
    root = paths.run_root().resolve()
    print(
        f"\nwarning: no daemon is running for this run root {root}, so {detail}.\n"
        f"The request is saved and takes effect when one starts:\n"
        f"  sciencehands start --repo {repo}",
        file=sys.stderr,
    )


def _container_is_running(session: dict) -> bool | None:
    """Whether resources can use the conversation, independent of registry health."""
    from sciencehands.app.data_models import AgentSession
    from sciencehands.app.session_manager import session_is_live

    return session_is_live(AgentSession.from_dict(session))


def _daemon_is_running(repo: str) -> bool:
    """Whether a daemon is polling this repo.

    A hard stop is only carried out by the daemon (`app.py` reaps the container
    and the tmux pane). Without one, `stop` writes a request nobody will ever
    act on — so refusing here on "it is still running" would be a trap with no
    way out. Ownership is the daemon's per-role lock, not its command line.
    """
    from sciencehands.app import control

    for role in ("coadvisor", "simulated_research_advisor", "cosolver"):
        try:
            with control.daemon_lock(repo, role):
                pass
        except RuntimeError:
            return True
        except OSError:
            return True  # cannot tell; assume one exists rather than invite a race
    return False


def _launcher_export(session: dict, name: str) -> str | None:
    """Read one `export NAME='...'` out of a session's launch.sh.

    That file *is* the runner's environment — ``session_manager.start_session``
    writes it at each launch — so it is ground truth for what the runner got,
    rather than an inference from the registry.
    """
    workspace = session.get("workspace_dir")
    if not workspace:
        return None
    try:
        text = (Path(workspace) / "launch.sh").read_text()
    except OSError:
        return None
    match = re.search(rf"^export {re.escape(name)}='(.*)'$", text, re.MULTILINE)
    if not match:
        return None
    return match.group(1).replace("'\\''", "'")


def _model_is_pinned_in_daemon(session: dict) -> bool:
    """Whether the daemon holds LLM_MODEL pinned from the shell that started it.

    When it does, no settings-file edit can change the runner's model — the
    daemon has to be restarted. Saying "edit the file" in that case sends the
    operator round a loop that cannot terminate.
    """
    pinned = _launcher_export(session, settings.SHELL_PINNED_ENV)
    return bool(pinned) and "LLM_MODEL" in pinned.split(",")


def _launcher_model(session: dict) -> str | None:
    """The LLM_MODEL a session's runner last actually started with.

    Read from its ``launch.sh`` rather than the registry because that file *is*
    the runner's environment: ``session_manager.start_session`` writes it from
    the daemon's ``os.environ``, which is what the runner inherits.
    """
    return _launcher_export(session, "LLM_MODEL")


def _warn_if_model_differs_from_running_session(
    repo: str, issue: int | None, env_file: Path | None
) -> None:
    """Say so when a session is about to relaunch on a different model than this shell resolves.

    Settings files are re-read for each session launch, so a file edit does take
    effect on the next relaunch. Two things still do not cross that boundary: a
    value exported in *this* terminal (the daemon never sees it), and the live
    conversation, which keeps the agent it was created with until it is reset.
    """
    # The caller's normal output is stdout, which block-buffers when piped; without
    # this the warning can surface above the action it is warning about.
    sys.stdout.flush()

    resolved = settings.resolve(env_file=env_file)
    wanted = resolved.get("LLM_MODEL")
    if not wanted:
        return

    sessions = _sessions_for(repo)
    if issue is not None:
        sessions = [s for s in sessions if s.get("issue_number") == issue]
    stale = {
        model
        for model in (_launcher_model(s) for s in sessions)
        if model and model != wanted
    }
    if not stale:
        return

    scope = f" --issue {issue}" if issue is not None else ""
    source = resolved.source("LLM_MODEL") or "shell"
    pinned = any(_model_is_pinned_in_daemon(s) for s in sessions)
    # A saved control request does not guarantee that a session can restart.
    print(
        f"\nthe resume control request is saved. Heads-up on the model only:\n"
        f"  this shell resolves LLM_MODEL to {wanted} [{source}], but "
        f"{'these sessions were' if len(stale) > 1 else 'this session was'} last "
        f"launched with {', '.join(sorted(stale))}.",
        file=sys.stderr,
    )
    if len(sessions) > 1:
        print(
            "Multiple sessions match; use `sciencehands status` to find their IDs "
            "and `reset-conversation --session-id ID` to reset one at a time.",
            file=sys.stderr,
        )

    if pinned:
        # Nothing short of restarting the daemon can change this, so say that
        # first — telling them to edit a file here is a loop with no exit.
        print(
            "The daemon was started with LLM_MODEL exported in its own shell, which\n"
            "outranks settings files for its lifetime. No file edit and no amount of\n"
            "stop/reset/resume will change it — repeating them will not help. Restart\n"
            "the daemon, in the terminal it is running in (which may not be this one):\n"
            f"  1. in the daemon's terminal: Ctrl-C\n"
            f"  2. unset LLM_MODEL        # or export the value you actually want\n"
            f"  3. sciencehands start --repo {repo}\n"
            f"  4. sciencehands stop --repo {repo}{scope}\n"
            f"  5. sciencehands reset-conversation --repo {repo}{scope}\n"
            f"  6. sciencehands resume --repo {repo}{scope}",
            file=sys.stderr,
        )
        return

    if source == "shell":
        print(
            "A shell export reaches only this terminal — the daemon relaunches runners\n"
            "from settings files, which it re-reads on every launch. Put the value where\n"
            "the daemon will read it, then clear the conversation built with the old one:\n"
            f"  1. sciencehands init      # or edit "
            f"{settings.display_path(settings.user_env_file())}\n"
            f"  2. sciencehands stop --repo {repo}{scope}\n"
            f"  3. sciencehands reset-conversation --repo {repo}{scope}\n"
            f"  4. sciencehands resume --repo {repo}{scope}",
            file=sys.stderr,
        )
        return

    print(
        "Settings files are re-read on each launch, so this takes effect once the\n"
        "session relaunches — but the conversation keeps the agent it was created\n"
        "with until it is reset:\n"
        f"  1. sciencehands stop --repo {repo}{scope}\n"
        f"  2. sciencehands reset-conversation --repo {repo}{scope}\n"
        f"  3. sciencehands resume --repo {repo}{scope}",
        file=sys.stderr,
    )


def _reset_conversation(
    repo: str,
    issue: int | None,
    coadvisor: bool,
    assume_yes: bool,
    target_session_id: str | None,
) -> int:
    """Retire one session's persisted conversation so the next run builds a fresh agent.

    Nothing is moved or deleted: bumping the epoch derives a different
    conversation id, and the retired conversation keeps its own. Restoring it is
    decrementing the number in the state file.

    Refuses while the session is running rather than stopping it here. A hard
    stop discards the agent's container-local checkout, which is a decision the
    operator should make with `stop` in front of them, and `stop` already knows
    how to reap containers — duplicating that teardown here is how the two drift
    apart.
    """
    from sciencehands.app import conversation_state as cs

    candidates = _sessions_for(repo)
    if issue is not None:
        candidates = [s for s in candidates if s.get("issue_number") == issue]
    elif coadvisor:
        candidates = [s for s in candidates if s.get("role") == "coadvisor"]
    elif target_session_id is not None:
        candidates = [s for s in candidates if s.get("session_id") == target_session_id]
    if not candidates:
        scope = f"{repo} coadvisor" if coadvisor else (
            f"{repo} issue #{issue}" if issue is not None else (
                f"{repo} session {target_session_id}" if target_session_id is not None else repo
            )
        )
        print(f"no tracked session for {scope}", file=sys.stderr)
        return 1
    if len(candidates) > 1:
        print(
            f"{len(candidates)} sessions match; use --issue N, --coadvisor, "
            "or --session-id ID to pick one:",
            file=sys.stderr,
        )
        for s in candidates:
            issue_label = f" issue #{s['issue_number']}" if s.get("issue_number") else ""
            print(f"  {s.get('session_id')}  ({s.get('role')}{issue_label})", file=sys.stderr)
        return 2

    session = candidates[0]
    session_id = session.get("session_id") or "?"
    workspace = session.get("workspace_dir")
    if not workspace:
        print(f"{session_id} has no workspace_dir; nothing to reset", file=sys.stderr)
        return 1

    reset_scope = (
        f" --issue {issue}" if issue is not None
        else " --coadvisor" if coadvisor
        else f" --session-id {shlex.quote(target_session_id)}" if target_session_id is not None
        else ""
    )
    control_issue = session.get("issue_number") if target_session_id is not None else issue
    stop_scope = f" --issue {control_issue}" if control_issue is not None else ""
    status = str(session.get("status") or "").lower()
    running = _container_is_running(session)
    # The container writes the conversation store, so it outranks the registry.
    live = running is not False

    if live:
        if not _daemon_is_running(repo):
            # Only the daemon carries out a hard stop and only the daemon moves
            # the registry. Without one, stop writes a request nobody will read.
            print(
                f"{session_id} is still up, but no daemon is running for {repo} — "
                f"so `stop` has nothing to carry it out and this cannot clear on "
                f"its own.\nStart the daemon; it reaps the session on its first "
                f"poll, then this will work:\n"
                f"  1. sciencehands start --repo {repo}\n"
                f"     wait for: control: stopped {session_id}\n"
                f"  2. Ctrl-C the daemon (optional)\n"
                f"  3. sciencehands reset-conversation --repo {repo}{reset_scope}",
                file=sys.stderr,
            )
            return 1
        print(
            f"{session_id} is {status or 'up'}. Stop it first, so the hard stop is "
            f"an explicit step:\n  sciencehands stop --repo {repo}{stop_scope}",
            file=sys.stderr,
        )
        return 1

    if status in _LIVE_STATUSES:
        print(
            f"note: the registry still lists {session_id} as {status}, but its "
            f"container is gone — proceeding.",
            file=sys.stderr,
        )

    conv_dir = Path(workspace) / cs.CONVERSATIONS_DIRNAME
    if not conv_dir.is_dir():
        print(f"{session_id} has no persisted conversation at {conv_dir}")
        print("nothing to reset; the next run starts fresh already")
        return 0

    state = cs.read_state(conv_dir)
    epoch = cs.current_epoch(state)
    saved = state.get("spec_fields") or {}
    print(f"session   {session_id}  ({session.get('role')})")
    print(f"workspace {workspace}")
    print(f"epoch     {epoch} -> {epoch + 1}")
    if saved.get("llm_model"):
        print(f"built with model {saved['llm_model']}")
    print("the current conversation is kept under its own id, not deleted")

    if not assume_yes and not _confirm(f"retire conversation epoch {epoch}?"):
        print("Not reset.")
        return 1

    from sciencehands.app.control import lifecycle_lock

    with lifecycle_lock(repo):
        fresh = [s for s in _sessions_for(repo) if s.get("session_id") == session_id]
        if len(fresh) != 1:
            print(f"{session_id} changed or disappeared; select it again", file=sys.stderr)
            return 1
        fresh_status = str(fresh[0].get("status") or "").lower()
        if fresh[0].get("workspace_dir") != workspace or (
            fresh_status in _LIVE_STATUSES and status not in _LIVE_STATUSES
        ):
            print(f"{session_id} changed during confirmation; select it again", file=sys.stderr)
            return 1
        if _container_is_running(fresh[0]) is not False:
            print(f"{session_id} is live or its resource state is unknown; stop it first", file=sys.stderr)
            return 1
        fresh_epoch = cs.current_epoch(cs.read_state(conv_dir))
        if fresh_epoch != epoch:
            print(
                f"{session_id} epoch changed from {epoch} to {fresh_epoch}; "
                "review the current conversation and confirm again",
                file=sys.stderr,
            )
            return 1
        written = cs.record_reset(conv_dir)
    print(f"\nreset to epoch {written['epoch']}")
    if session.get("role") == "swe-agent":
        print(
            "The fresh conversation will not contain the original task history. "
            "Prefer re-delegating the task with its context, or explicitly restart "
            "this session after releasing repository/issue holds:"
        )
        resume_scope = f" --session-id {shlex.quote(session_id)}"
    else:
        print("resume to start a fresh conversation with the current agent spec:")
        resume_scope = stop_scope
    print(
        f"  sciencehands resume --repo {repo}"
        + resume_scope
    )
    return 0


def _report(errors: list, warnings: list) -> None:
    for w in warnings:
        print(f"warning: {w}", file=sys.stderr)
    for e in errors:
        print(f"error: {e}", file=sys.stderr)


def _repo_from_daemon_args(daemon_args: list) -> str | None:
    """The --repo the daemon will use, as passed through to it.

    `start` forwards unknown flags rather than parsing them, so the repo is only
    available here as an argv pair.
    """
    for i, arg in enumerate(daemon_args):
        if arg == "--repo" and i + 1 < len(daemon_args):
            return daemon_args[i + 1]
        if arg.startswith("--repo="):
            return arg.split("=", 1)[1]
    return None


def _clear_hold_for_start(repo: str, keep: bool) -> None:
    """Release a leftover pause/stop so `start` actually starts.

    The control file outlives the daemon, so a repo stopped yesterday comes back
    held today — the daemon polls, queues triggers, and starts nothing, which
    reads as a broken start rather than a remembered decision. Typing `start` is
    an explicit statement of intent to run, so it wins.

    `--keep-hold` preserves the old behaviour, for a supervisor restarting a
    daemon that was deliberately stopped: there the hold is the point, and
    silently resuming agents would be the bug.
    """
    try:
        state = read_control(repo)
    except Exception as e:  # never block a start on run-control bookkeeping
        print(f"[sciencehands start] could not read run control ({e})", file=sys.stderr)
        return
    if state.reset_hold or state.pending_stops:
        print(
            f"[sciencehands start] preserving incomplete stop/reset hold on {repo}; "
            "resolve teardown errors or explicitly retry the failed lifecycle operation."
        )
        return
    if state.mode is RunMode.RUNNING:
        return

    held = state.mode.value
    if keep:
        print(
            f"[sciencehands start] {repo} is {held} and --keep-hold was passed: "
            f"polling and queueing, starting no sessions. "
            f"Release it with `sciencehands resume --repo {repo}`."
        )
        return

    depth = spool_depth(repo)
    set_mode(repo, RunMode.RUNNING)
    detail = f" (set by {state.actor}" + (f": {state.note}" if state.note else "") + ")"
    print(
        f"[sciencehands start] cleared the {held} hold on {repo}{detail}; "
        f"pass --keep-hold to start held instead."
    )
    if depth:
        print(f"[sciencehands start] {depth} queued trigger(s) will be replayed")


def _start(args: argparse.Namespace, daemon_args: list, env_file: Path | None) -> int:
    from sciencehands import launch, setup_wizard

    def _settings_problems():
        res = settings.resolve(env_file=env_file)
        errors, warnings = settings.check(res)
        if args.enable_otel and not res.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"):
            errors.append(
                "--enable-otel needs OTEL_EXPORTER_OTLP_TRACES_ENDPOINT: the collector's "
                "address as seen from Docker, e.g. http://<this machine's LAN IP>:4318"
            )
        return res, errors, warnings

    res, errors, warnings = _settings_problems()
    # Only offer init when it could actually help. A shell-exported value outranks
    # every file, so offering to rewrite one sends the operator through the whole
    # wizard to be told the same thing again.
    fixable_by_init = errors and not all(
        settings.SHELL_OVERRIDE_HINT in e for e in errors
    )
    if errors and sys.stdin.isatty() and fixable_by_init:
        _report(errors, [])
        if _confirm("Run `sciencehands init` to fix this now?"):
            setup_wizard.run_init(settings.user_env_file(), env_file=env_file)
            res, errors, warnings = _settings_problems()
    secrets_file = next(
        path for label, path in res.files if label == "secrets.env"
    )
    if not errors:
        errors += launch.preflight(secrets_file=secrets_file)
    _report(errors, warnings)
    if errors:
        return 2

    env = launch.with_venv(settings.launch_env(res, env_file=env_file))
    if args.enable_otel:
        for key, value in launch.OTEL_DEFAULTS.items():
            env[key] = env.get(key) or value
    used = [str(path) for _, path in res.files if path.is_file()]
    print(
        "[sciencehands start] settings from: shell"
        + "".join(f", {u}" for u in used)
        + "  (`sciencehands config show` for details)"
    )
    # Which model, and why: it is the one setting whose fallback is data (the first
    # model the LiteLLM proxy config serves), so an unexpected value is worth seeing
    # before a run rather than as a 400 from the proxy mid-run.
    print(f"[sciencehands start] model: {res.get('LLM_MODEL')}  [{res.source('LLM_MODEL')}]")
    # Before the daemon reads the control file, not after: it decides on its
    # first poll whether to start sessions.
    start_repo = _repo_from_daemon_args(daemon_args)
    if start_repo:
        settings.apply_to_environ(res, os.environ)
        _clear_hold_for_start(start_repo, args.keep_hold)
    return launch.run(
        env,
        daemon_args,
        with_advisor=args.with_simulated_research_advisor,
        advisor_role_config=args.advisor_role_config,
    )


def _init(args: argparse.Namespace, env_file: Path | None) -> int:
    from sciencehands import health, launch, setup_wizard

    target = args.output_file.expanduser() if args.output_file else settings.user_env_file()
    if not sys.stdin.isatty():
        print(
            f"`sciencehands init` is interactive, and stdin is not a terminal. Write "
            f"{target} directly instead: one KEY='value' per line "
            "(`sciencehands config show` lists the keys).",
            file=sys.stderr,
        )
        return 2
    return setup_wizard.run_init(
        target, repo=args.repo, env_file=env_file, preflight=launch.preflight,
        health=None if args.skip_health else health.run_checks,
    )


def _doctor(args: argparse.Namespace, env_file: Path | None) -> int:
    from sciencehands import health, launch, setup_wizard

    res = settings.resolve(env_file=env_file)
    ok = setup_wizard.check_setup(
        res, args.repo, setup_wizard.Prompter(),
        preflight=launch.preflight, health=health.run_checks,
    )
    print("\nAll checks passed." if ok else "\nSome checks failed; see above.")
    return 0 if ok else 1


def _config_show(env_file: Path | None) -> int:
    res = settings.resolve(env_file=env_file)
    print("Settings files, highest precedence first (the shell outranks all of them):")
    for label, path in res.files:
        notes = "" if path.is_file() else "  (not found)"
        if label == "secrets.env":
            notes += "  (agent-safe settings only)"
        print(f"  {label:<11} {path}{notes}")

    width = max(len(s.name) for s in settings.SETTINGS)
    group = None
    for s in settings.SETTINGS:
        if s.group != group:
            group = s.group
            print(f"\n{group}")
        r = res.values.get(s.name)
        if r is None:
            print(f"  {s.name:<{width}}  -")
            continue
        shown = settings.mask(r.value) if s.secret else r.value
        print(f"  {s.name:<{width}}  {shown}  [{r.source}]")

    if res.extras:
        print("\nOther keys from settings files (passed to the daemon unchecked)")
        for name, r in sorted(res.extras.items()):
            shown = settings.mask(r.value) if settings.is_secret_name(name) else r.value
            print(f"  {name:<{width}}  {shown}  [{r.source}]")

    errors, warnings = settings.check(res)
    if errors or warnings:
        print()
        for w in warnings:
            print(f"warning: {w}")
        for e in errors:
            print(f"error:   {e}")
    return 0


def _config_set(key: str, value: str | None, env_file: Path | None) -> int:
    """``config set KEY VALUE`` / ``config unset KEY``: edit one settings-file line."""
    import difflib

    name = key.strip().upper()
    setting = settings.BY_NAME.get(name)
    if setting is None:
        close = difflib.get_close_matches(name, settings.BY_NAME, n=1)
        hint = f" Did you mean {close[0]}?" if close else ""
        print(
            f"error: {key} is not a ScienceHands setting.{hint} "
            "`sciencehands config show` lists them.",
            file=sys.stderr,
        )
        return 2
    if setting.secret and value is not None:
        print(
            f"error: {name} is a secret; a command-line value would end up in your "
            "shell history. Use `sciencehands init`, or edit the settings file.",
            file=sys.stderr,
        )
        return 2
    if value is not None:
        value = value.strip()
        if setting.choices:
            value = value.upper()
    target = env_file.expanduser() if env_file else settings.user_env_file()
    try:
        settings.update_env_file(target, {name: value})
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if value is None:
        default = f" (default: {setting.default})" if setting.default else ""
        print(f"Removed {name} from {settings.display_path(target)}{default}.")
    else:
        print(f"Set {name}={value} in {settings.display_path(target)}.")
    if os.environ.get(name) is not None:
        print(
            f"warning: {name} is also exported in this shell, which outranks the "
            f"settings file; run `unset {name}` to use the saved value.",
            file=sys.stderr,
        )
    print("A running daemon picks this up when it is next started.")
    return 0


def _main() -> int:
    ap = argparse.ArgumentParser(
        prog="sciencehands",
        description="Start a ScienceHands daemon, then pause, stop, or resume it.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
        allow_abbrev=False,
    )
    env_file_help = "Read settings from PATH, overriding the user settings file"
    ap.add_argument("--env-file", type=Path, metavar="PATH", default=None, help=env_file_help)
    sub = ap.add_subparsers(dest="command", required=True)

    def _env_file_opt(p: argparse.ArgumentParser) -> None:
        # Accepted after the subcommand too. SUPPRESS, or the subparser's default
        # would overwrite a value given before the subcommand.
        p.add_argument(
            "--env-file", type=Path, metavar="PATH", default=argparse.SUPPRESS, help=env_file_help
        )

    p_start = sub.add_parser(
        "start",
        help="Run the daemon in this terminal (replaces scripts/run_app.sh)",
        description=(
            "Resolve settings, check tmux and Docker, and run the daemon in this "
            "terminal. Any flag not listed here is passed to the daemon — e.g. "
            "--repo, --agent-role, --clear-sessions, --dry-run."
        ),
        allow_abbrev=False,
    )
    _env_file_opt(p_start)
    p_start.add_argument(
        "--with-simulated-research-advisor",
        action="store_true",
        help="Also run the simulated research advisor daemon, stopped with this one",
    )
    p_start.add_argument(
        "--advisor-role-config",
        default="level1_auto_approve.yaml",
        help="Advisor config under agents/config/simulated_research_advisor/ "
        "(level1_auto_approve.yaml, level2_auto_approve_with_persona.yaml, "
        "level3_pr_review_with_persona.yaml)",
    )
    p_start.add_argument(
        "--keep-hold",
        action="store_true",
        help="Start held if the repo is paused or stopped, instead of releasing it",
    )
    p_start.add_argument(
        "--enable-otel",
        action="store_true",
        help="Export traces; requires OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
    )

    p_init = sub.add_parser(
        "init", help="Interactively write your settings file, then check it"
    )
    _env_file_opt(p_init)
    p_init.add_argument(
        "--output-file", type=Path, metavar="PATH", default=None,
        help="Write host settings to PATH. Defaults to the user settings file; "
             "does not redirect agent secrets.",
    )
    p_init.add_argument(
        "--repo", default=None, help="OWNER/REPO to test GitHub access against"
    )
    p_init.add_argument(
        "--skip-health", action="store_true",
        help="Skip team setup and health checks (image pull, LLM test request, MCP servers)",
    )

    p_doctor = sub.add_parser(
        "doctor",
        help=(
            "Check that a first run will work: settings, GitHub, Team Renderer App, "
            "image, LLM, MCP servers"
        ),
    )
    _env_file_opt(p_doctor)
    p_doctor.add_argument(
        "--repo", default=None,
        help="OWNER/REPO to check GitHub access and permissions against",
    )

    p_help = sub.add_parser(
        "help", help="Show this help, or `help <command>` for one command"
    )
    p_help.add_argument(
        "topic", nargs="?", help="Command to explain (start, init, status, …)"
    )

    p_config = sub.add_parser("config", help="Inspect and change settings")
    config_sub = p_config.add_subparsers(dest="config_command", required=True)
    p_show = config_sub.add_parser(
        "show", help="Every setting's value (secrets masked) and where it came from"
    )
    _env_file_opt(p_show)
    p_set = config_sub.add_parser(
        "set", help="Save a setting to your settings file (or --env-file)"
    )
    _env_file_opt(p_set)
    p_set.add_argument("key", help="Setting name, as `sciencehands config show` lists it")
    p_set.add_argument("value")
    p_unset = config_sub.add_parser(
        "unset", help="Remove a setting from your settings file, back to its default"
    )
    _env_file_opt(p_unset)
    p_unset.add_argument("key")

    p_app = sub.add_parser("github-app", help="Register your own GitHub App for ScienceHands")
    app_sub = p_app.add_subparsers(dest="app_command", required=True)
    p_app_create = app_sub.add_parser(
        "create",
        help="Create the App in your browser and save its credentials to your settings file",
    )
    _env_file_opt(p_app_create)
    p_app_create.add_argument(
        "--org", default=None,
        help="Organization to own the App (default: your personal account)",
    )
    p_app_create.add_argument(
        "--name", default=None,
        help="App name; must be unique on the whole GitHub instance, not just your "
             "account (default: ScienceHands, or ScienceHands Team Renderer with "
             "--renderer; followed by your account name when another App has it)",
    )
    p_app_create.add_argument(
        "--renderer", action="store_true",
        help="Create the Team Renderer App instead, then install it, set its Actions "
             "secrets and add it to ruleset bypass lists",
    )
    p_app_create.add_argument(
        "--repo", action="append", default=[], metavar="OWNER/REPO",
        help="With --renderer: the repositories to configure (repeatable; default: "
             "those the App is installed on)",
    )
    p_app_create.add_argument(
        "--host", default=None,
        help="GitHub host (default: SCIENCEHANDS_GITHUB_HOST, else github.com)",
    )

    p_app_check = app_sub.add_parser(
        "check",
        help="Compare the configured App's permissions with what ScienceHands needs",
    )
    _env_file_opt(p_app_check)
    p_app_check.add_argument(
        "--repo", default=None,
        help="Also check what this OWNER/REPO's installation has accepted",
    )

    p_app_share = app_sub.add_parser(
        "share",
        help="Print your GitHub App's settings (no key) for a team member to join with",
    )
    _env_file_opt(p_app_share)
    p_app_join = app_sub.add_parser(
        "join",
        help="Use your team's GitHub App: shared settings plus your own private key",
    )
    _env_file_opt(p_app_join)
    p_app_join.add_argument(
        "settings", help="The file `github-app share` produced, or - to paste it",
    )
    p_app_join.add_argument(
        "--key", type=Path, required=True,
        help="Your private key (.pem) for the App, generated on its settings page",
    )
    p_app_join.add_argument(
        "--skip-check", action="store_true",
        help="Do not ask GitHub whether the key belongs to the App",
    )

    def _add(name: str, help_text: str):
        p = sub.add_parser(name, help=help_text)
        _env_file_opt(p)
        p.add_argument("--repo", default=None, help="OWNER/REPO to control")
        p.add_argument(
            "--issue",
            type=int,
            default=None,
            help="Target only this Issue's cosolver, leaving the rest running",
        )
        return p

    p_pause = _add("pause", "Soft hold: agents finish the current step, then wait")
    p_pause.add_argument("--note", default="", help="Reason, shown by `status`")
    p_stop = _add("stop", "Hard hold: kill agent activity now (state is preserved)")
    p_stop.add_argument("--note", default="", help="Reason, shown by `status`")
    p_resume = _add(
        "resume", "Resume from a pause or stop (stopped SWE agents require --session-id)"
    )
    p_resume.add_argument(
        "--session-id", default=None,
        help="Explicitly restart one stopped SWE session; repository/issue holds must be released first",
    )

    p_status = sub.add_parser("status", help="Show control mode and sessions")
    _env_file_opt(p_status)
    p_status.add_argument("--repo", default=None, help="OWNER/REPO to inspect")

    p_reset = sub.add_parser(
        "reset-repo",
        help="DESTRUCTIVE: wipe a repo back to a blank slate + ScienceHands scaffolding",
    )
    _env_file_opt(p_reset)
    # Required, unlike the control commands: inferring the target of an
    # irreversible wipe from "the last repo you happened to pause" is a footgun.
    p_reset.add_argument("--repo", required=True, help="OWNER/REPO to reset")
    p_reset.add_argument(
        "--yes", action="store_true", help="Skip the confirmation prompt"
    )
    p_reset.add_argument(
        "--no-scaffold",
        action="store_true",
        help="Leave the repo blank without installing team scaffolding",
    )
    p_reset.add_argument(
        "--copy-from",
        metavar="OWNER/REPO",
        default=None,
        help=(
            "Start the default branch from a snapshot of this repo's default "
            "branch (files only, no history) instead of a blank README. The "
            "source is only read, never changed."
        ),
    )
    p_reset.add_argument(
        "--copy-ref",
        metavar="REF",
        default=None,
        help=(
            "With --copy-from: copy the tree at this commit SHA (full or short), "
            "tag, or branch instead of the default branch's tip"
        ),
    )

    p_reset_conv = sub.add_parser(
        "reset-conversation",
        help="Retire one session's persisted conversation so it rebuilds the agent",
        description=(
            "A resumed session restores the agent it was created with, so a changed "
            "model, prompt, tool list or team overlay is otherwise ignored. This "
            "retires that conversation; the next resume builds a fresh one. Nothing "
            "is deleted — the old conversation keeps its own id."
        ),
    )
    _env_file_opt(p_reset_conv)
    p_reset_conv.add_argument("--repo", default=None, help="OWNER/REPO to act on")
    reset_scope = p_reset_conv.add_mutually_exclusive_group()
    reset_scope.add_argument(
        "--issue", type=int, default=None,
        help="Target sessions associated with this issue; must resolve to one session",
    )
    reset_scope.add_argument(
        "--coadvisor", action="store_true",
        help="Target the repository's coadvisor when other sessions exist",
    )
    reset_scope.add_argument(
        "--session-id", default=None,
        help="Target a specific session ID, including an SWE-agent session",
    )
    p_reset_conv.add_argument(
        "--yes", action="store_true", help="Skip the confirmation prompt"
    )

    p_viewer = sub.add_parser("viewer", help="Browse live agent sessions or benchmark archives")
    _env_file_opt(p_viewer)
    sources = p_viewer.add_mutually_exclusive_group()
    sources.add_argument("--run-root", default=None, help="Live session run root")
    sources.add_argument("--archive-root", default="", help="Benchmark results directory")
    p_viewer.add_argument("--registry", default=None, help="Live session registry")
    p_viewer.add_argument("--port", type=int, default=8765)

    args, rest = ap.parse_known_args()
    env_file = args.env_file
    if args.command == "start":
        # Before the event-suppression default below: the daemon is not this
        # terminal, and must not inherit it.
        return _start(args, [a for a in rest if a != "--"], env_file)
    if rest:
        ap.error(f"unrecognized arguments: {' '.join(rest)}")

    # `help` is the spelled-out `-h`: same text, and `help <command>` for a subcommand.
    if args.command == "help":
        if args.topic is None:
            ap.print_help()
            return 0
        target = sub.choices.get(args.topic)
        if target is None:
            ap.error(
                f"unknown command {args.topic!r}; choose from "
                + ", ".join(sub.choices)
            )
        target.print_help()
        return 0

    # Shared helpers emit __OH_EVENT__ lines on stderr for the agent transport.
    # This is an operator's terminal, not a transport.
    os.environ.setdefault(SUPPRESS_EVENTS_ENV, "1")
    if args.command == "init":
        return _init(args, env_file)
    if args.command == "doctor":
        return _doctor(args, env_file)
    if args.command == "config":
        if args.config_command == "set":
            return _config_set(args.key, args.value, env_file)
        if args.config_command == "unset":
            return _config_set(args.key, None, env_file)
        return _config_show(env_file)

    # Read the settings files the daemon was started with, so this finds the same
    # session registry, control dir, and GitHub credentials it uses.
    settings.apply_to_environ(settings.resolve(env_file=env_file), os.environ)
    if args.command == "github-app" and args.app_command in ("share", "join"):
        from sciencehands.app import github_app_share

        try:
            if args.app_command == "share":
                sys.stdout.write(github_app_share.share_block())
                print(github_app_share.share_hint(), file=sys.stderr)
                return 0
            github_app_share.run_join(
                args.settings, args.key,
                settings_file=env_file.expanduser() if env_file else None,
                check=not args.skip_check,
            )
            return 0
        except github_app_share.JoinError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
    if args.command == "github-app" and args.app_command == "check":
        from sciencehands.app import github_app_check, gh_app_auth

        try:
            return github_app_check.run_check(repo=args.repo)
        except gh_app_auth.GhAppAuthError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
    if args.command == "github-app" and args.renderer:
        from sciencehands.app import github_app_create, team_render_app

        try:
            team_render_app.run_create_renderer(
                name=args.name,
                org=args.org,
                repos=args.repo,
                host=args.host,
                settings_file=env_file.expanduser() if env_file else None,
            )
        except github_app_create.AppCreateError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        return 0
    if args.command == "github-app":
        from sciencehands.app import github_app_create

        if args.repo:
            print("error: --repo applies only with --renderer", file=sys.stderr)
            return 2
        try:
            github_app_create.run_create(
                name=args.name,
                org=args.org,
                host=args.host,
                settings_file=env_file.expanduser() if env_file else None,
            )
        except github_app_create.AppCreateError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        return 0
    if args.command == "viewer":
        from sciencehands.viewer import server

        server.serve(
            run_root=args.run_root,
            registry_path=args.registry,
            archive_root=args.archive_root,
            port=args.port,
        )
        return 0
    repo = _resolve_repo(args.repo)

    if args.command == "resume" and args.session_id is not None:
        if args.issue is not None:
            ap.error("--session-id and --issue cannot be used together")
        return _resume_swe_session(repo, args.session_id)

    if args.command in ("reset-repo", "status", "reset-conversation"):
        if args.command == "reset-repo":
            if args.copy_ref and not args.copy_from:
                ap.error("--copy-ref needs --copy-from")
            result = _reset_repo(
                repo,
                args.yes,
                not args.no_scaffold,
                copy_from=args.copy_from,
                copy_ref=args.copy_ref,
            )
        elif args.command == "status":
            result = _print_status(repo)
        else:
            result = _reset_conversation(
                repo, args.issue, args.coadvisor, args.yes, args.session_id
            )
        if result == 0:
            _remember_repo(repo)
        return result

    mode = {
        "pause": RunMode.PAUSED,
        "stop": RunMode.STOPPED,
        "resume": RunMode.RUNNING,
    }[args.command]

    state = set_mode(
        repo,
        mode,
        issue_number=args.issue,
        note=getattr(args, "note", ""),
    )
    _remember_repo(repo)

    scope = f"issue #{args.issue}" if args.issue is not None else "all sessions"
    verb = {
        RunMode.PAUSED: "pausing",
        RunMode.STOPPED: "stopping",
        RunMode.RUNNING: "resuming",
    }[mode]
    print(f"{verb} {repo} ({scope})")
    if mode is RunMode.RUNNING:
        depth = spool_depth(repo)
        if depth:
            print(f"  {depth} queued trigger(s) will be replayed")
    print(f"  requested at {state.requested_at}")
    sys.stdout.flush()
    _warn_if_no_daemon(repo, mode)
    if mode is RunMode.RUNNING:
        _warn_if_crashed_sessions_need_recovery(repo, args.issue)
        _warn_if_model_differs_from_running_session(repo, args.issue, env_file)
    return 0


def main() -> int:
    try:
        return _main()
    except (RuntimeError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
