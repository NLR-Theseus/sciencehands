"""Reset a target repo to a blank slate carrying only the ScienceHands scaffolding.

**This is destructive and most of it cannot be undone from the GitHub UI**: the
default branch is force-pushed back to a single commit, every other branch is
deleted, and discussions and GitHub Actions workflow runs are deleted outright. Issues and PRs are deleted when the
token has repo admin and closed otherwise (GitHub has no "delete PR" at all), so
completed work stays visible when deletion is not permitted.

Live agents on the target are torn down first — their containers and tmux panes
are reaped and the repo is held at ``stopped`` for the duration — because an agent
that keeps pushing while the wipe runs is the one thing that can undo it.

The caller is responsible for confirming with the operator — see
``sciencehands.cli``. Nothing here prompts.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Callable, List, Optional

from sciencehands.app import control, file_state
from sciencehands.github import gh as _github_gh, resolve_github_token_from_host
from sciencehands.github_host import (
    clone_url,
    gh_cli_env,
    github_host,
    parse_repo_url,
    repo_slug,
)

if TYPE_CHECKING:
    from sciencehands.app.session_manager import SessionRegistry

#: install.sh pushes the scaffold here and opens a PR from it.
SCAFFOLD_BRANCH = "sciencehands/team-setup"
RESET_BRANCH_PREFIX = "sciencehands/reset"

DEFAULT_README = """# {name}

Managed by [ScienceHands](https://github.com/NLR-Theseus/sciencehands).

This repository was reset to a blank slate. The team-management scaffolding
(`.github/workflows/render_team.yaml`, `team.json`) is installed; research work
starts from the pinned team discussion or a new Issue.
"""


class ResetError(RuntimeError):
    pass


#: Paths ``--copy-from`` never copies. The roster workflow has to arrive through
#: the setup PR (the installer does nothing when the default branch already has
#: it), and a discussion id names a discussion in the source repo, not the target.
COPY_EXCLUDE = (".github/workflows/render_team.yaml", ".github/team-discussion.json")


@dataclass
class CopySource:
    """A snapshot of another repo's default branch for the reset to start from.

    Fetched before the operator is asked to confirm, so an unreadable source stops
    the reset before anything is touched. Call ``cleanup`` when done.
    """

    repo: str
    sha: str
    #: a checkout with ``.git`` and ``COPY_EXCLUDE`` already removed
    path: Path
    files: int

    @property
    def label(self) -> str:
        return f"{self.repo}@{self.sha[:8]}"

    def cleanup(self) -> None:
        shutil.rmtree(self.path.parent, ignore_errors=True)


@dataclass
class RepoSurvey:
    """What a reset would destroy. Rendered for the operator before anything runs."""

    repo: str
    default_branch: str = "main"
    open_issues: int = 0
    closed_issues: int = 0
    open_prs: int = 0
    closed_prs: int = 0
    discussions: int = 0
    #: every branch except the default one
    other_branches: List[str] = field(default_factory=list)
    tracked_files: int = 0
    #: GitHub Actions runs, any status. None = no available credential can read
    #: Actions (the App is usually not granted it), so the count is unknown.
    workflow_runs: Optional[int] = None
    can_delete_issues: bool = False
    can_force_push: Optional[bool] = None

    @property
    def total_issues(self) -> int:
        return self.open_issues + self.closed_issues

    @property
    def total_prs(self) -> int:
        return self.open_prs + self.closed_prs


@dataclass
class ResetReport:
    discussions_deleted: int = 0
    issues_deleted: int = 0
    issues_closed: int = 0
    prs_closed: int = 0
    branches_deleted: int = 0
    workflow_runs_cancelled: int = 0
    workflow_runs_deleted: int = 0
    default_branch_wiped: bool = False
    scaffold_installed: bool = False
    scaffold_pr: Optional[int] = None
    #: whether GitHub says the setup PR merges cleanly. None = it had not finished
    #: computing that before the reset returned. The reset leaves the PR *open* on
    #: purpose (see _install_scaffold), so this is the thing worth reporting.
    scaffold_mergeable: Optional[bool] = None
    #: ids of the live agent sessions torn down before the wipe started.
    sessions_stopped: List[str] = field(default_factory=list)
    #: names of agent-server containers reaped, including leaks no session row
    #: accounted for (see reap_containers).
    containers_reaped: List[str] = field(default_factory=list)
    #: URL of the human-gated reset PR used when the default branch cannot be
    #: force-pushed. No destructive cleanup runs until that PR is merged.
    reset_pr_url: Optional[str] = None
    #: session ids whose persisted conversation was retired (epoch bumped) so the
    #: next launch does not resume the pre-reset agenda. See retire_conversations.
    conversations_retired: List[str] = field(default_factory=list)
    #: ``owner/repo@sha`` whose content the default branch now holds (--copy-from)
    copied_from: Optional[str] = None
    warnings: List[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def gh(
    args: List[str],
    cwd: Optional[str] = None,
    timeout: int = 30,
    env: Optional[dict] = None,
) -> subprocess.CompletedProcess:
    """Keep reset calls on the host-resolved token, not the daemon's cache."""
    if env is None:
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        if token:
            env = {**os.environ, **gh_cli_env(token)}
    return _github_gh(args, cwd=cwd, timeout=timeout, env=env)


def _gh_json(args: List[str], default=None):
    """Run a ``gh`` command expecting JSON; return ``default`` on any failure."""
    proc = gh(args, timeout=120)
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        return default
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        return default


def _graphql(query: str, **variables) -> dict:
    args = ["api", "graphql", "-f", f"query={query}"]
    for k, v in variables.items():
        args += ["-f", f"{k}={v}"]
    proc = gh(args, timeout=120)
    if proc.returncode != 0:
        raise ResetError(f"graphql failed: {(proc.stderr or '').strip()}")
    data = json.loads(proc.stdout or "{}")
    if data.get("errors"):
        raise ResetError(f"graphql errors: {data['errors']}")
    return data.get("data") or {}


def ensure_token(repo: str) -> str:
    """Resolve a token and publish it to this process's environment.

    Call this BEFORE surveying. Without it the `gh` CLI silently falls back to
    the operator's own `gh auth login` credentials: the survey would report what
    *they* can see and delete while the reset acted as somebody else.

    The token is minted from the configured GitHub App. A personal token in the
    environment is not accepted: the reset acts as the same App the agents do.
    (Admin-only deletions still use the operator's credentials; see
    ``_deletion_credentials``.)
    """
    token, source = resolve_github_token_from_host(repo)
    if source != "github-app" or not token:
        from sciencehands.settings import NO_GITHUB_APP_HELP

        raise ResetError("no GitHub App configured. " + NO_GITHUB_APP_HELP)
    os.environ["GH_TOKEN"] = token
    os.environ["GITHUB_TOKEN"] = token
    return source


def _registry_path(repo: str) -> Path:
    """The registry holding ``repo``'s sessions (its own file, or the old shared one)."""
    from sciencehands.paths import session_registry_for_reading

    return session_registry_for_reading(repo)


def active_sessions(repo: str) -> List[str]:
    """Registered sessions to verify before reset, regardless of health status."""
    return [s["session_id"] for s in _all_session_records(repo)]


def stop_sessions(
    repo: str, log: Callable[[str], None] = print, *,
    registry: Optional[SessionRegistry] = None,
) -> List[str]:
    """Verify teardown of registered and attributable orphan sessions for ``repo``.

    Uses the normal stop path regardless of registry status; workspaces remain.
    Orphan SWE sessions accept both ``swe`` and ``swe-agent`` ID prefixes.
    """
    from sciencehands.app.data_models import AgentRole, AgentSession, SessionStatus
    from sciencehands.app.session_manager import (
        SessionManager, SessionRegistry, run_root, running_agent_containers,
        sanitize_tmux_name, session_id_belongs_to_repo,
    )

    registry = registry if registry is not None else SessionRegistry(_registry_path(repo))
    manager = SessionManager("coadvisor", registry=registry, max_cosolvers=0)
    owned_ids = {
        sid for sid in running_agent_containers().values()
        if sid and session_id_belongs_to_repo(sid, repo)
    }
    if run_root().exists():
        owned_ids.update(
            path.name for path in run_root().iterdir()
            if path.is_dir() and not path.is_symlink() and session_id_belongs_to_repo(path.name, repo)
        )
    known_ids = {session.session_id for session in registry.sessions.values()}
    for sid in sorted(owned_ids - known_ids):
        role = next(
            role for role in AgentRole
            if sid.startswith(f"sh_{role.value}_")
            or (role is AgentRole.SWE_AGENT and sid.startswith("sh_swe_"))
        )
        session = AgentSession(
            session_id=sid, repo=repo, role=role,
            tmux_session_name=sanitize_tmux_name(sid), workspace_dir=str(run_root() / sid),
            status=SessionStatus.CRASHED,
        )
        registry.register(session)

    stopped = []
    for key, session in sorted(registry.sessions.items(), key=lambda item: item[1].session_id):
        if session.repo != repo:
            continue
        log(f"  stopping {session.session_id}")
        manager.stop_session(key)
        stopped.append(session.session_id)
    return stopped


def _all_session_records(repo: str) -> List[dict]:
    """Every registry row for ``repo``, any status, oldest id first.

    This includes already-stopped rows: a
    persisted conversation from a session that ended before this reset still
    carries the old agent spec, and a coadvisor resuming it repeats whatever
    plan/agenda it had — including delegations for issues this reset is about to
    close. Only a live daemon can *run* one of these, but the state file itself
    outlives the row.
    """
    try:
        data = json.loads(_registry_path(repo).read_text())
    except FileNotFoundError:
        return []
    except (OSError, json.JSONDecodeError) as exc:
        raise ResetError(f"Cannot read session registry: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("sessions", {}), dict):
        raise ResetError("Invalid session registry")
    rows = []
    for sid, s in (data.get("sessions") or {}).items():
        if not isinstance(s, dict):
            raise ResetError(f"Invalid session registry row: {sid}")
        if s.get("repo") != repo:
            continue
        rows.append({**s, "session_id": str(s.get("session_id") or sid)})
    return sorted(rows, key=lambda s: s["session_id"])


def retire_conversations(repo: str, log: Callable[[str], None] = print) -> List[str]:
    """Bump the epoch on every session's persisted conversation for ``repo``.

    Reconciles reset-repo with reset-conversation (``sciencehands.cli
    ._reset_conversation``): the wipe otherwise leaves the coadvisor's restored
    conversation intact, so it resumes its pre-reset agenda and re-delegates work
    for issues this same reset just closed. Nothing is deleted — the retired
    conversation keeps its own id under the bumped epoch, exactly like a manual
    ``reset-conversation``.

    Covers every session row for ``repo``, not just live ones: a session that was
    already stopped before this reset still has a persisted conversation on disk,
    and it is exactly as capable of driving a stale agenda on the next launch.
    Safe to call unconditionally — a session with no persisted conversation is a
    no-op.
    """
    from sciencehands.app import conversation_state as cs

    retired = []
    for rec in _all_session_records(repo):
        workspace = rec.get("workspace_dir") or ""
        if not workspace:
            continue
        conv_dir = Path(workspace) / cs.CONVERSATIONS_DIRNAME
        if not conv_dir.is_dir():
            continue
        cs.record_reset(conv_dir)
        sid = rec["session_id"]
        log(f"  retired conversation for {sid}")
        retired.append(sid)
    return retired


def discard_queued_work(repo: str, *, registry: Optional[SessionRegistry] = None) -> None:
    from sciencehands.app.session_manager import SessionRegistry

    registry = registry if registry is not None else SessionRegistry(_registry_path(repo))
    control.discard_resume_work(repo, advance_generation=True)
    generation = control.read_control(repo).work_generation
    for session in registry.sessions.values():
        if session.repo != repo:
            continue
        if session.workspace_dir:
            workspace = Path(session.workspace_dir)
            for folder, pattern in (("inbox", "trigger_*.json"), ("outbox", "action_*.json")):
                for path in (workspace / folder).glob(pattern):
                    path.unlink()
            for path in (workspace / "recovery_notifications").glob("*.json"):
                path.replace(path.with_name(f"{path.name}.retired-{generation}"))
        session.pending_triggers = []
    registry.save()
    with file_state.metadata_lock(control.spool_path(repo)):
        control.spool_path(repo).unlink(missing_ok=True)


def agent_containers(repo: str) -> List[str]:
    """Running agent-server containers Docker still holds for ``repo``.

    The second half of the answer to "is anything still live on this repo?", and
    the half the registry cannot give: ``run_app.sh --clear-sessions`` deletes the
    registry and the whole run root without stopping any container, so a leaked
    agent server survives with nothing on the host pointing at it. Docker still
    knows, via the run-root bind mount the runner gave it.
    """
    from sciencehands.app.session_manager import agent_containers_for_repo

    return agent_containers_for_repo(repo)


def reap_containers(repo: str, log: Callable[[str], None] = print) -> List[str]:
    """Stop the containers ``agent_containers`` found. Returns the names stopped.

    Runs after stop_sessions, which reaps the containers it has ids for; what is
    left here is the leaks — sessions whose ``container.id`` was deleted out from
    under them, or which were never in this registry at all.
    """
    from sciencehands.app.session_manager import stop_agent_containers

    return stop_agent_containers(repo, log)

# ---------------------------------------------------------------------------
# survey
# ---------------------------------------------------------------------------


def survey(repo: str) -> RepoSurvey:
    """Count what a reset would destroy. Read-only; degrades rather than raising."""
    meta = _gh_json(["repo", "view", repo, "--json", "defaultBranchRef,viewerPermission"], {})
    default_branch = ((meta or {}).get("defaultBranchRef") or {}).get("name") or "main"
    perm = (meta or {}).get("viewerPermission") or ""

    s = RepoSurvey(
        repo=repo,
        default_branch=default_branch,
        # Issue deletion needs repo admin. Knowing up front lets the preview say
        # "deleted" or "closed" honestly instead of promising one and doing the other.
        can_delete_issues=(perm == "ADMIN"),
    )
    s.can_force_push = _force_push_allowed(repo, default_branch, log=lambda _: None)

    for state, attr in (("open", "open_issues"), ("closed", "closed_issues")):
        items = _gh_json(
            ["issue", "list", "--repo", repo, "--state", state, "--json", "number",
             "--limit", "1000"], []
        )
        setattr(s, attr, len(items or []))
    for state, attr in (("open", "open_prs"), ("closed", "closed_prs")):
        items = _gh_json(
            ["pr", "list", "--repo", repo, "--state", state, "--json", "number",
             "--limit", "1000"], []
        )
        setattr(s, attr, len(items or []))

    branches = _gh_json(["api", f"repos/{repo}/branches?per_page=100"], []) or []
    s.other_branches = [
        b["name"] for b in branches if b.get("name") and b["name"] != default_branch
    ]

    try:
        owner, name = repo.split("/", 1)
        data = _graphql(
            "query($owner:String!,$name:String!){repository(owner:$owner,name:$name)"
            "{discussions(first:100){totalCount}}}",
            owner=owner,
            name=name,
        )
        s.discussions = (
            ((data.get("repository") or {}).get("discussions") or {}).get("totalCount") or 0
        )
    except ResetError:
        pass  # discussions may be disabled; nothing to delete either way

    s.workflow_runs = _count_workflow_runs(repo)

    tree = _gh_json(
        ["api", f"repos/{repo}/git/trees/{default_branch}?recursive=1"], {}
    ) or {}
    s.tracked_files = len(
        [n for n in (tree.get("tree") or []) if n.get("type") == "blob"]
    )
    return s


def render_survey(s: RepoSurvey, copy_from: Optional[CopySource] = None) -> str:
    """The operator-facing preview. Says what will happen, not what exists."""
    content = (
        f"content of {copy_from.label}, {copy_from.files} file(s)"
        if copy_from
        else "README only"
    )
    if s.can_force_push is False:
        return "\n".join([
            f"About to request a reset  {s.repo}",
            "",
            f"  default branch   {s.default_branch}: {s.tracked_files} tracked file(s) "
            f"-> reset through a PR requiring human approval ({content})",
            "  other branches   unchanged",
            "  issues           unchanged",
            "  pull requests    unchanged except for the new reset PR",
            "  discussions      unchanged",
            "  workflow runs    unchanged",
            "  live sessions    unchanged",
            "",
            "WARNING: force-pushing the default branch is not allowed. This command",
            "will open a reset PR and stop; a human must approve and merge it.",
        ])

    # `viewerPermission` reports ADMIN for a human collaborator, but does not map
    # cleanly onto a GitHub App installation — an App with administration rights
    # can often still delete. So promise deletion only when it is certain, and
    # otherwise describe the fallback rather than ruling deletion out.
    issue_verb = (
        "deleted"
        if s.can_delete_issues
        else "deleted if the token permits, else closed"
    )
    default_action = f"force-pushed to a single commit ({content})"
    lines = [
        f"About to reset  {s.repo}",
        "",
        f"  default branch   {s.default_branch}: {s.tracked_files} tracked file(s) "
        f"-> {default_action}",
        f"  other branches   {len(s.other_branches)} -> deleted"
        + (f"  [{', '.join(s.other_branches[:6])}"
           + (", …" if len(s.other_branches) > 6 else "") + "]"
           if s.other_branches else ""),
        f"  issues           {s.total_issues} "
        f"({s.open_issues} open, {s.closed_issues} closed) -> {issue_verb}",
        f"  pull requests    {s.total_prs} "
        f"({s.open_prs} open, {s.closed_prs} closed) -> closed (GitHub cannot delete PRs)",
        f"  discussions      {s.discussions} -> deleted",
        "  workflow runs    "
        + (
            f"{s.workflow_runs} -> cancelled if still running, then deleted"
            if s.workflow_runs is not None
            else "unknown: no credential can read Actions, so the reset will stop\n"
            "                   before anything is wiped. " + _actions_fix_hint()
        ),
    ]

    # Part of "what will happen", not a warning appended to it: a live agent keeps
    # polling, commenting, and pushing, so the reset stops them before it touches
    # anything on GitHub and the prompt below is the operator's consent to that.
    live = active_sessions(s.repo)
    if live:
        shown = ", ".join(live[:4]) + (", …" if len(live) > 4 else "")
        lines.append(
            f"  live sessions    {len(live)} -> stopped first  [{shown}]"
        )
    # Counted separately from the sessions above because the two can disagree, and
    # when they do it is this number that matters: a container with no session row
    # is one nothing else on this machine can still stop.
    containers = agent_containers(s.repo)
    if containers:
        shown = ", ".join(_short_container(c) for c in containers[:4]) + (
            ", …" if len(containers) > 4 else ""
        )
        lines.append(
            f"  agent containers {len(containers)} -> reaped first  [{shown}]"
        )

    lines += [
        "",
        "  then opens a fresh ScienceHands team-scaffolding PR, left open for you",
        f"  to review and merge onto {s.default_branch}.",
        "",
        "WARNING: if workflow runs cannot be verified as stopped, reset-repo exits",
        "early before wiping GitHub content. Agents may already have been stopped.",
        "",
        "This rewrites history on the default branch and cannot be undone.",
    ]
    if live or containers:
        lines += [
            "Stopping the agents reaps their containers and tmux panes; their",
            "workspaces stay on disk, but anything they had not pushed is orphaned.",
        ]
    return "\n".join(lines)


def _short_container(name: str) -> str:
    """First field of an ``agent-server-<uuid>`` name — enough to spot it in
    ``docker ps`` without spending a preview line per container."""
    prefix = "agent-server-"
    return name[len(prefix):].split("-")[0] if name.startswith(prefix) else name[:12]


# ---------------------------------------------------------------------------
# steps
# ---------------------------------------------------------------------------


def _delete_discussions(repo: str, log: Callable[[str], None]) -> int:
    owner, name = repo.split("/", 1)
    list_q = (
        "query($owner:String!,$name:String!){repository(owner:$owner,name:$name){"
        "discussions(first:100){nodes{id title}}}}"
    )
    del_m = "mutation($id:ID!){deleteDiscussion(input:{id:$id}){clientMutationId}}"
    deleted = 0
    while True:
        try:
            data = _graphql(list_q, owner=owner, name=name)
        except ResetError as e:
            log(f"  discussions: could not list ({e}); skipping")
            return deleted
        nodes = ((data.get("repository") or {}).get("discussions") or {}).get("nodes") or []
        if not nodes:
            return deleted
        progressed = 0
        for n in nodes:
            try:
                _graphql(del_m, id=n["id"])
                deleted += 1
                progressed += 1
            except ResetError as e:
                log(f"  could not delete discussion {n.get('title')!r}: {e}")
        # Without this a permanently-undeletable discussion would loop forever:
        # the list query keeps returning it and nothing ever changes.
        if progressed == 0:
            return deleted


def _close_prs(repo: str, log: Callable[[str], None]) -> int:
    """Close every open PR. GitHub has no delete-PR API, so closing is the floor."""
    items = _gh_json(
        ["pr", "list", "--repo", repo, "--state", "open", "--json", "number", "--limit", "1000"],
        [],
    ) or []
    closed = 0
    for it in items:
        proc = gh(["pr", "close", str(it["number"]), "--repo", repo], timeout=60)
        if proc.returncode == 0:
            closed += 1
        else:
            log(f"  could not close PR #{it['number']}: {(proc.stderr or '').strip()}")
    return closed


#: Env vars that pin ``gh`` to a token. Clearing both makes ``gh`` fall back to the
#: login stored in its own keyring — the operator's, not the agents'.
_GH_TOKEN_VARS = ("GH_TOKEN", "GITHUB_TOKEN")
#: Their GitHub Enterprise counterparts, cleared for the same reason.
_GH_ENTERPRISE_TOKEN_VARS = ("GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")


def _deletion_credentials() -> List[tuple]:
    """Credentials to try for deleting issues, most appropriate first.

    Deleting an issue needs repo admin. The App installation token everything else
    in this module uses does not have it ("Viewer not authorized to delete"), so a
    reset used to fall back to closing — and the closed issues stayed visible to
    the agents. A coadvisor asked to assign a literature-review task found the
    pre-reset #369, saw it closed, and declined to create the task.

    ``reset-repo`` is a command a person runs, not an agent action, so using an
    admin credential here is appropriate. In order:

    1. ``SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN`` — the documented admin-scoped
       token, kept out of agent containers, for exactly this kind of write.
    2. The operator's own ``gh`` login, by running ``gh`` without a token in the
       environment. Whoever can run a destructive reset of a repo usually has
       admin on it.
    3. The App token, as before — harmless to try, and it works where the App
       has been granted admin.

    Returns ``(label, env)`` pairs; ``env`` is passed straight to ``gh``.
    """
    from sciencehands.github import load_github_token

    # gh_cli_env adds GH_HOST, and mirrors the token into GH_ENTERPRISE_TOKEN, when
    # the deployment is not on github.com: gh ignores GH_TOKEN for any other host.
    # On github.com it adds exactly the GH_TOKEN/GITHUB_TOKEN pair, as before.
    base = {
        k: v for k, v in os.environ.items()
        if k not in _GH_TOKEN_VARS + _GH_ENTERPRISE_TOKEN_VARS
    }
    creds = []
    provision = os.environ.get("SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN")
    if provision:
        creds.append(("provisioning token", {**base, **gh_cli_env(provision)}))
    creds.append(("your gh login", {**base, **gh_cli_env(None)}))
    app = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or load_github_token()
    if app:
        creds.append(("App token", {**base, **gh_cli_env(app)}))
    return creds


def _delete_issue(repo: str, number: str, env: dict):
    # Delete the specified issue using the provided environment for authentication.
    return gh(["issue", "delete", number, "--repo", repo, "--yes"], timeout=60, env=env)


def _is_permission_error(proc) -> bool:
    err = (proc.stderr or "").lower()
    return (
        "not authorized" in err
        or "must have admin" in err
        or "resource not accessible" in err
        or "http 401" in err
        or "http 403" in err
    )


def _purge_issues(repo: str, log: Callable[[str], None]) -> tuple:
    """Delete every issue, falling back to closing only when no credential can.

    Returns ``(deleted, closed)``. The credential is settled on the first issue and
    reused for the rest: a permission failure moves on to the next credential, any
    other failure is reported for that issue alone and does not burn a credential.
    """
    items = _gh_json(
        ["issue", "list", "--repo", repo, "--state", "all", "--json", "number,state",
         "--limit", "1000"],
        [],
    ) or []
    deleted = closed = 0
    candidates = _deletion_credentials()
    chosen_env = None
    warned = False
    for it in items:
        number = str(it["number"])
        ok = False
        if chosen_env is not None:
            proc = _delete_issue(repo, number, chosen_env)
            ok = proc.returncode == 0
            if not ok:
                log(f"  could not delete issue #{number}: {(proc.stderr or '').strip()}")
        else:
            while candidates and not ok:
                label, env = candidates[0]
                proc = _delete_issue(repo, number, env)
                if proc.returncode == 0:
                    chosen_env, ok = env, True
                    log(f"  deleting issues with {label}")
                elif _is_permission_error(proc):
                    candidates.pop(0)
                else:
                    log(f"  could not delete issue #{number}: {(proc.stderr or '').strip()}")
                    break
            if chosen_env is None and not candidates and not warned:
                warned = True
                log(
                    "  WARNING: no available credential can delete issues — closing "
                    "instead. Closed issues stay visible to the agents, which may treat "
                    "old tasks as already done. Set SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN "
                    "to an admin token, or `gh auth login` as a repo admin, and reset again."
                )
        if ok:
            deleted += 1
            continue
        if (it.get("state") or "").upper() == "OPEN":
            if gh(["issue", "close", number, "--repo", repo], timeout=60).returncode == 0:
                closed += 1
    return deleted, closed


#: How long to wait for cancelled runs to finish before deleting them. A run
#: cannot be deleted until it has completed, and cancelling takes a few seconds.
RUN_CANCEL_WAIT_S = 60


def _list_workflow_runs(
    repo: str, env: dict, per_page: int = 100, *, status: str = "", page: int = 1
):
    """One page of runs as ``(proc, runs, total_count)``; runs is [] on failure."""
    query = f"per_page={per_page}&page={page}" + (f"&status={status}" if status else "")
    proc = gh(["api", f"repos/{repo}/actions/runs?{query}"], timeout=60, env=env)
    if proc.returncode != 0:
        return proc, [], None
    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return proc, [], None
    if not isinstance(data, dict):
        return proc, [], None
    return proc, data.get("workflow_runs") or [], data.get("total_count")


#: Every status a run can have before it completes, as GitHub's ``status`` filter
#: names them. Listing by status finds an old stuck run however many finished
#: runs are newer than it; a plain listing only shows the newest page.
_UNFINISHED_RUN_STATUSES = ("queued", "in_progress", "waiting", "requested", "pending")


def _unfinished_runs(repo: str, env: dict) -> Optional[List[dict]]:
    """Every run not yet completed, or None when a listing failed.

    None is not "nothing is running": a failed or unreadable page proves nothing,
    and treating it as empty would let the wipe go ahead while a render runs.
    """
    found: dict = {}
    for status in _UNFINISHED_RUN_STATUSES:
        page = 1
        while True:
            proc, runs, total = _list_workflow_runs(repo, env, status=status, page=page)
            if proc.returncode != 0 or total is None:
                return None
            for r in runs:
                if r.get("status") != "completed":
                    found[r["id"]] = r
            if len(runs) < 100:
                break
            page += 1
    return list(found.values())


def _actions_fix_hint() -> str:
    """How to give reset-repo a credential that can manage this host's Actions."""
    from sciencehands.github_host import github_host, is_dotcom

    login = "gh auth login" if is_dotcom() else f"gh auth login --hostname {github_host()}"
    return (
        f"Fix: run `{login}` as an admin of the repo, or set "
        "SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN to an admin token with repo and workflow "
        "scopes, then run the reset again."
    )


def _probe_outcome(label: str, proc) -> tuple:
    """Why a credential could not list the runs: ``("denied" | "failed", reason)``.

    A 404 is "denied", not a service failure: GitHub answers 404 for a private
    repo the caller may not see, and the survey has already shown the repo exists.
    """
    from sciencehands.github_host import github_host

    err = (proc.stderr or "").lower()
    if "gh auth login" in err or "not logged in" in err:
        return "denied", f"not logged in to {github_host()}"
    if "http 404" in err:
        if label == "your gh login":
            return "denied", (
                f"cannot see the repository (not logged in to {github_host()}, "
                "or that account has no access)"
            )
        return "denied", "cannot see the repository"
    if _is_permission_error(proc):
        if "http 401" in err:
            return "denied", "authentication failed (token invalid or expired)"
        if label == "App token":
            return "denied", "no Actions permission (expected: the App is not given one)"
        return "denied", "no Actions permission"
    if proc.returncode == 0:
        return "failed", "invalid response from GitHub"
    first = (proc.stderr or "").strip().splitlines()[:1]
    return "failed", (first[0] if first else f"failed (exit {proc.returncode})")


def _actions_credentials(repo: str, *, require_reader: bool = False) -> List[tuple]:
    """Every credential that can read this repo's Actions, admin-first.

    Managing runs needs the Actions permission, which the ScienceHands App is
    normally not granted, so this walks the same list issue deletion uses. Being
    able to read runs does not prove a credential can cancel or delete them, so
    all readers are kept and a mutation that is refused moves on to the next.
    When ``require_reader`` is true and none can read, raise ``ResetError``
    saying, credential by credential, why not, and how to fix it.
    """
    readers = []
    outcomes = []
    if not os.environ.get("SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN"):
        outcomes.append(("provisioning token", "denied", "not set"))
    for label, env in _deletion_credentials():
        proc, runs, total = _list_workflow_runs(repo, env, per_page=1)
        if proc.returncode == 0 and isinstance(total, int) and isinstance(runs, list):
            readers.append((label, env))
        else:
            outcomes.append((label, *_probe_outcome(label, proc)))
    if require_reader and not readers:
        width = max(len(label) for label, _, _ in outcomes) if outcomes else 0
        detail = "\n".join(f"  {label:<{width}}  {reason}" for label, _, reason in outcomes)
        if any(kind == "failed" for _, kind, _ in outcomes):
            raise ResetError(
                "could not verify the repo's workflow runs: GitHub did not answer "
                "properly, so stopping before anything is wiped:\n"
                f"{detail}\n"
                "Check GitHub connectivity and run the reset again."
            )
        raise ResetError(
            "no credential can read the repo's workflow runs, so the reset cannot check "
            "that no render is still running and stops before anything is wiped:\n"
            f"{detail}\n"
            + _actions_fix_hint()
        )
    return readers


def _count_workflow_runs(repo: str) -> Optional[int]:
    creds = _actions_credentials(repo)
    if not creds:
        return None
    proc, _, total = _list_workflow_runs(repo, creds[0][1], per_page=1)
    if proc.returncode != 0 or not isinstance(total, int):
        return None
    return total


def _clear_workflow_runs(
    repo: str, log: Callable[[str], None], *, delete: bool = True
) -> tuple:
    """Cancel every unfinished workflow run and wait for them to stop, then (with
    ``delete``) delete every run.

    Returns ``(cancelled, deleted)``. Old runs are not harmless leftovers: a run
    still queued from the repo's previous life holds the workflow's concurrency
    group, so the fresh setup's first run waits behind it — for a day, when it
    was queued for a runner label that no longer exists. And a render run still
    in flight can push generated files onto the freshly wiped branch, which is
    why the cancel-only pass before the wipe also waits, and raises
    ``ResetError`` if it cannot verify the run list or a run is still in progress
    when the wait runs out.
    """
    creds = _actions_credentials(repo, require_reader=not delete)
    if not creds:
        log(
            "  workflow runs: no available credential can manage Actions; skipping. "
            "Set SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN to an admin token to clear them."
        )
        return 0, 0

    def env() -> dict:
        return creds[0][1]

    def mutate(method: str, path: str) -> bool:
        """Run one cancel/delete, falling back to the next credential when refused."""
        while creds:
            proc = gh(
                ["api", "-X", method, f"repos/{repo}/actions/runs/{path}"],
                timeout=60, env=env(),
            )
            if proc.returncode == 0:
                return True
            if not _is_permission_error(proc):
                return False
            label = creds.pop(0)[0]
            log(f"  {label} can read workflow runs but not manage them; trying the next credential")
        return False

    def no_writer() -> bool:
        if creds:
            return False
        log(
            "  WARNING: no available credential can cancel or delete workflow runs. "
            "Set SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN to a token with Actions write access."
        )
        return True

    def unverified(when: str) -> None:
        msg = (
            f"could not list the repo's workflow runs {when}, so it is not known "
            "whether a render is still running"
        )
        if not delete:
            raise ResetError(
                f"{msg}. Stopping before anything is wiped, since a running render "
                "could push onto the wiped branch. Check the repo's Actions tab, "
                "then run the reset again."
            )
        log(f"  WARNING: {msg}")

    cancelled = 0
    unfinished = _unfinished_runs(repo, env())
    if unfinished is None:
        unverified("before cancelling them")
        unfinished = []
    for r in unfinished:
        if mutate("POST", f"{r['id']}/cancel"):
            cancelled += 1
    if no_writer():
        return cancelled, 0
    if unfinished:
        log(f"  cancelled {cancelled} unfinished workflow run(s) with {creds[0][0]}")

    # Cancelling is asynchronous: wait until the runs have actually stopped, so
    # none can still push, and so they become deletable. A poll that fails keeps
    # waiting: only a successful listing can show the runs have stopped.
    deadline = time.monotonic() + RUN_CANCEL_WAIT_S
    forced = False
    verified = True
    while unfinished and time.monotonic() < deadline:
        time.sleep(2)
        polled = _unfinished_runs(repo, env())
        verified = polled is not None
        if verified:
            unfinished = polled
        if unfinished and not forced and time.monotonic() > deadline - RUN_CANCEL_WAIT_S / 2:
            forced = True
            for r in unfinished:
                mutate("POST", f"{r['id']}/force-cancel")
                if no_writer():
                    unverified("after force-cancelling them")
                    return cancelled, 0
    if not verified:
        unverified("after cancelling them")
    running = [r for r in unfinished if r.get("status") == "in_progress"]
    if running and not delete:
        raise ResetError(
            f"{len(running)} workflow run(s) were still running {RUN_CANCEL_WAIT_S}s after "
            f"being cancelled (ids {', '.join(str(r['id']) for r in running)}). Stopping "
            "before anything is wiped, since a running render could push onto the wiped "
            "branch. Cancel them in the repo's Actions tab, then run the reset again."
        )
    if unfinished:
        log(f"  WARNING: {len(unfinished)} workflow run(s) never finished cancelling")
    if not delete:
        return cancelled, 0

    deleted = 0
    while creds:
        # Deleting the newest page exposes the next one, so this reaches every run.
        _, done, _ = _list_workflow_runs(repo, env(), status="completed")
        progressed = 0
        for r in done:
            if mutate("DELETE", str(r["id"])):
                deleted += 1
                progressed += 1
        # Same guard as discussions: a run that refuses deletion must not loop.
        if not done or progressed == 0:
            break
    no_writer()
    log(f"  deleted {deleted} workflow run(s)")
    return cancelled, deleted


def _source_credentials(host: Optional[str] = None) -> List[tuple]:
    """Tokens to try for reading the ``--copy-from`` source, as ``(label, token)``.

    The App token first: it is what the rest of the reset uses. But it is scoped
    to the App's installations, and the source is often a repo the App was never
    installed on, so the operator's own credentials follow (the same ones
    ``_deletion_credentials`` falls back to).
    """
    creds = []
    app = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if app:
        creds.append(("App token", app))
    provision = os.environ.get("SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN")
    if provision:
        creds.append(("provisioning token", provision))
    base = {
        k: v for k, v in os.environ.items()
        if k not in _GH_TOKEN_VARS + _GH_ENTERPRISE_TOKEN_VARS
    }
    proc = gh(
        ["auth", "token", "--hostname", host or github_host()],
        env={**base, **gh_cli_env(None, host)},
    )
    mine = (proc.stdout or "").strip() if proc.returncode == 0 else ""
    if mine:
        creds.append(("your gh login", mine))
    return creds


def fetch_copy_source(
    source: str, ref: Optional[str] = None, log: Callable[[str], None] = print
) -> CopySource:
    """Snapshot ``source`` (``owner/repo`` or a URL) for ``reset_repo(copy_from=)``.

    Takes the tree at ``ref`` (a commit SHA, short SHA, tag, or branch), or at the
    tip of the default branch when there is none. Only the tree is copied, not the
    history: the reset leaves the target with a single commit either way.
    """
    parsed = parse_repo_url(source)
    host, slug = parsed if parsed else (None, repo_slug(source))
    if not slug:
        raise ResetError(f"--copy-from must be OWNER/REPO or a repo URL, got {source!r}")
    if ref is not None and (not ref.strip() or ref.startswith("-")):
        raise ResetError(f"--copy-ref must name a commit, tag, or branch, got {ref!r}")
    # The default branch's tip is all a shallow clone has; any other commit needs
    # the history to find it (GitHub will not serve a short SHA on its own).
    depth = [] if ref else ["--depth", "1"]

    tmp = Path(tempfile.mkdtemp(prefix="sciencehands-copy-from-"))
    dest = tmp / slug.split("/", 1)[1]
    errors = []
    for label, token in _source_credentials(host) + [("no credentials", None)]:
        proc = subprocess.run(
            ["git", "clone", "--quiet", *depth, clone_url(slug, token, host), str(dest)],
            capture_output=True, text=True,
        )
        if proc.returncode == 0:
            break
        err = (proc.stderr or "").strip()
        errors.append(f"{label}: {err.replace(token, '***') if token else err}")
        shutil.rmtree(dest, ignore_errors=True)
    else:
        shutil.rmtree(tmp, ignore_errors=True)
        raise ResetError(
            f"could not read {slug} with any available credential\n  "
            + "\n  ".join(errors)
        )

    if ref:
        sha = _checkout_ref(dest, ref)
        if not sha:
            shutil.rmtree(tmp, ignore_errors=True)
            raise ResetError(f"{slug} has no commit, tag, or branch {ref!r}")
    else:
        sha = subprocess.run(
            ["git", "-C", str(dest), "rev-parse", "HEAD"],
            capture_output=True, text=True,
        ).stdout.strip()
    shutil.rmtree(dest / ".git")
    for rel in COPY_EXCLUDE:
        if (dest / rel).is_file():
            (dest / rel).unlink()
            log(f"  not copying {rel} (the reset installs its own)")
    files = sum(1 for p in dest.rglob("*") if p.is_file())
    src = CopySource(repo=slug, sha=sha, path=dest, files=files)
    log(f"  copying {files} file(s) from {src.label} ({label})")
    return src


def _checkout_ref(clone_dir: Path, ref: str) -> str:
    """Check out ``ref`` in a fresh clone and return its full SHA, or "" if absent.

    A branch other than the default one exists in the clone only as
    ``origin/<branch>``, so that spelling is tried second.
    """
    for candidate in (ref, f"origin/{ref}"):
        proc = subprocess.run(
            ["git", "-C", str(clone_dir), "rev-parse", "--verify", "--quiet",
             f"{candidate}^{{commit}}"],
            capture_output=True, text=True,
        )
        sha = (proc.stdout or "").strip()
        if proc.returncode == 0 and sha:
            subprocess.run(
                ["git", "-C", str(clone_dir), "checkout", "--quiet", "--detach", sha],
                check=True, capture_output=True, text=True,
            )
            return sha
    return ""


def _fill_tree(clone_dir: Path, name: str, copy_from: Optional[CopySource]) -> None:
    """Write the reset's content into an emptied work tree.

    The source's files when there is one, and the default README unless the
    source brings its own.
    """
    if copy_from is not None:
        shutil.copytree(copy_from.path, clone_dir, dirs_exist_ok=True, symlinks=True)
    readme = clone_dir / "README.md"
    if not readme.exists():
        readme.write_text(DEFAULT_README.format(name=name))


def _reset_commit_message(copy_from: Optional[CopySource]) -> str:
    if copy_from is None:
        return "Reset repository for ScienceHands"
    return f"Reset repository for ScienceHands from {copy_from.label}"


def _wipe_default_branch(
    repo: str,
    default_branch: str,
    token: str,
    log: Callable[[str], None],
    copy_from: Optional[CopySource] = None,
) -> None:
    """Force the default branch back to a single commit.

    That commit holds a README, or the ``copy_from`` snapshot when one is given.
    """
    name = repo.split("/", 1)[1]
    tmp = Path(tempfile.mkdtemp(prefix="sciencehands-reset-"))
    clone_dir = tmp / name
    try:
        auth_url = clone_url(repo, token)
        proc = subprocess.run(
            ["git", "clone", "--quiet", auth_url, str(clone_dir)],
            capture_output=True, text=True,
        )
        if proc.returncode != 0:
            raise ResetError(f"clone failed: {proc.stderr.strip()}")

        def _git(*args: str) -> str:
            p = subprocess.run(
                ["git", "-C", str(clone_dir), *args], capture_output=True, text=True
            )
            if p.returncode != 0:
                raise ResetError(f"git {' '.join(args)} failed: {p.stderr.strip()}")
            return p.stdout

        _git("config", "user.name", "sciencehands")
        _git("config", "user.email", "sciencehands@users.noreply.github.com")

        # Orphan branch, not a revert: the point is a repo with no prior history,
        # and a revert commit would leave every old file recoverable in the log.
        _git("checkout", "--orphan", "sciencehands-reset")
        _git("rm", "-rf", "--cached", ".")
        for child in clone_dir.iterdir():
            if child.name == ".git":
                continue
            shutil.rmtree(child) if child.is_dir() else child.unlink()

        _fill_tree(clone_dir, name, copy_from)
        _git("add", "-A")
        _git("commit", "-m", _reset_commit_message(copy_from))
        _git("push", "--force", "origin", f"HEAD:{default_branch}")
        log(
            f"  default branch {default_branch} reset to a single commit"
            + (f" holding {copy_from.label}" if copy_from else "")
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _force_push_allowed(
    repo: str, default_branch: str, log: Callable[[str], None]
) -> bool:
    """Return whether GitHub reports the default branch as unprotected.

    An unreadable or malformed response is treated as protected. Attempting a
    destructive push to discover the answer would be too late to fall back
    cleanly, and GitHub App installations commonly cannot inspect protection
    details even when they can read the branch itself.
    """
    proc = gh(["api", f"repos/{repo}/branches/{default_branch}"], timeout=60)
    if proc.returncode != 0:
        log(
            "  could not confirm force-push permission; using a human-approved "
            "reset PR"
        )
        return False
    try:
        branch = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        log(
            "  could not confirm force-push permission; using a human-approved "
            "reset PR"
        )
        return False
    if not isinstance(branch, dict):
        log(
            "  could not confirm force-push permission; using a human-approved "
            "reset PR"
        )
        return False
    if branch.get("protected") is False:
        return True
    protection = branch.get("protection") or {}
    return (protection.get("allow_force_pushes") or {}).get("enabled") is True


def _open_reset_pull_request(
    repo: str,
    default_branch: str,
    token: str,
    log: Callable[[str], None],
    copy_from: Optional[CopySource] = None,
) -> str:
    """Push a content-reset commit and open a PR requiring human approval."""
    name = repo.split("/", 1)[1]
    branch = f"{RESET_BRANCH_PREFIX}-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}"
    tmp = Path(tempfile.mkdtemp(prefix="sciencehands-reset-pr-"))
    clone_dir = tmp / name
    try:
        auth_url = clone_url(repo, token)
        proc = subprocess.run(
            [
                "git", "clone", "--quiet", "--branch", default_branch,
                auth_url, str(clone_dir),
            ],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise ResetError(f"clone failed: {proc.stderr.strip()}")

        def _git(*args: str) -> str:
            result = subprocess.run(
                ["git", "-C", str(clone_dir), *args], capture_output=True, text=True
            )
            if result.returncode != 0:
                raise ResetError(
                    f"git {' '.join(args)} failed: {result.stderr.strip()}"
                )
            return result.stdout

        _git("config", "user.name", "sciencehands")
        _git("config", "user.email", "sciencehands@users.noreply.github.com")
        _git("checkout", "-b", branch)
        _git("rm", "-rf", ".")
        _fill_tree(clone_dir, name, copy_from)
        _git("add", "-A")
        _git("commit", "-m", _reset_commit_message(copy_from))
        _git("push", "-u", "origin", branch)

        replacement = (
            f"the content of `{copy_from.label}`"
            if copy_from
            else "a blank ScienceHands README"
        )
        body = (
            "The default branch is protected, so ScienceHands could not perform "
            "the requested force-push reset. This PR replaces the tracked content "
            f"with {replacement}.\n\n"
            "**Human approval is required. Review and merge this PR to complete "
            "the repository content reset.**"
        )
        proc = gh(
            [
                "pr", "create", "--repo", repo, "--base", default_branch,
                "--head", branch, "--title", "Reset repository for ScienceHands",
                "--body", body, "--draft",
            ],
            timeout=120,
        )
        if proc.returncode != 0:
            raise ResetError(
                f"reset branch {branch} was pushed, but opening its PR failed: "
                f"{(proc.stderr or '').strip()}"
            )
        url = (proc.stdout or "").strip().splitlines()[-1]
        if not url.startswith("https://"):
            raise ResetError(
                f"reset branch {branch} was pushed, but GitHub returned no PR URL"
            )
        log(f"  opened reset PR requiring human approval: {url}")
        return url
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _delete_branches(
    repo: str, branches: List[str], log: Callable[[str], None]
) -> int:
    deleted = 0
    for branch in branches:
        proc = gh(
            ["api", "-X", "DELETE", f"repos/{repo}/git/refs/heads/{branch}"], timeout=60
        )
        if proc.returncode == 0:
            deleted += 1
        else:
            log(f"  could not delete branch {branch}: {(proc.stderr or '').strip()}")
    return deleted


#: GitHub computes PR mergeability asynchronously — a read taken right after the
#: PR is created (or force-pushed) always answers UNKNOWN — so it is polled.
MERGEABILITY_TRIES = 6
MERGEABILITY_DELAY_S = 2.0


def _rebase_scaffold_branch(
    repo: str, default_branch: str, log: Callable[[str], None]
) -> Optional[str]:
    """Replay the scaffold branch as one commit on top of the current default head.

    Returns the new head sha, ``""`` when no rebase was needed, or ``None`` on
    failure.

    install.sh cuts the branch from the default head, but in a reset that head is
    seconds old and something may still move it — a daemon still polling this repo,
    a roster-render workflow run left over from the repo's previous life. The setup
    PR then refuses to merge with ``Base branch was modified``, or conflicts on the
    very files the scaffolding adds (``TEAM.md``, ``team.json``). Replanting the
    scaffold *tree* onto the current head removes the conflict by construction: the
    PR becomes exactly one commit whose tree is the intended end state, so there is
    nothing left for git to reconcile.
    """
    base = _gh_json(["api", f"repos/{repo}/git/ref/heads/{default_branch}"], {}) or {}
    base_sha = str((base.get("object") or {}).get("sha") or "").strip()
    head = _gh_json(["api", f"repos/{repo}/git/ref/heads/{SCAFFOLD_BRANCH}"], {}) or {}
    head_sha = str((head.get("object") or {}).get("sha") or "").strip()
    if not base_sha or not head_sha:
        return None

    commit = _gh_json(["api", f"repos/{repo}/git/commits/{head_sha}"], {}) or {}
    tree_sha = str((commit.get("tree") or {}).get("sha") or "").strip()
    if not tree_sha:
        return None
    if [str(p.get("sha") or "") for p in (commit.get("parents") or [])] == [base_sha]:
        return ""  # already sitting on the current head; leave the PR alone

    message = str(
        commit.get("message")
        or "sciencehands: install team-management workflow and scripts"
    )
    proc = gh(
        ["api", "-X", "POST", f"repos/{repo}/git/commits",
         "-f", f"message={message}", "-f", f"tree={tree_sha}",
         "-f", f"parents[]={base_sha}"],
        timeout=60,
    )
    if proc.returncode != 0:
        log(f"  could not rebuild {SCAFFOLD_BRANCH}: {(proc.stderr or '').strip()}")
        return None
    try:
        new_sha = str(json.loads(proc.stdout or "{}").get("sha") or "")
    except json.JSONDecodeError:
        new_sha = ""
    if not new_sha:
        return None

    proc = gh(
        ["api", "-X", "PATCH", f"repos/{repo}/git/refs/heads/{SCAFFOLD_BRANCH}",
         "-f", f"sha={new_sha}", "-F", "force=true"],
        timeout=60,
    )
    if proc.returncode != 0:
        log(f"  could not move {SCAFFOLD_BRANCH}: {(proc.stderr or '').strip()}")
        return None
    log(f"  rebased {SCAFFOLD_BRANCH} onto {default_branch}@{base_sha[:7]}")
    return new_sha


def _pr_mergeable(
    repo: str,
    number: int,
    tries: Optional[int] = None,
    delay_s: Optional[float] = None,
) -> Optional[bool]:
    """Whether GitHub says the PR merges cleanly; ``None`` if it never decides.

    Read from the module constants rather than default arguments so a caller (or a
    test) can shorten the poll without rebinding the function.
    """
    tries = MERGEABILITY_TRIES if tries is None else tries
    delay_s = MERGEABILITY_DELAY_S if delay_s is None else delay_s
    for attempt in range(tries):
        data = _gh_json(
            ["pr", "view", str(number), "--repo", repo, "--json", "mergeable"], {}
        ) or {}
        state = str(data.get("mergeable") or "").upper()
        if state == "MERGEABLE":
            return True
        if state == "CONFLICTING":
            return False
        if attempt < tries - 1:
            time.sleep(delay_s)
    return None


def _install_scaffold(
    repo: str,
    default_branch: str,
    token: str,
    report: ResetReport,
    log: Callable[[str], None],
) -> None:
    """Install the team scaffolding as an open, one-click-mergeable setup PR.

    The reset deliberately does **not** merge it. A freshly reset repo should look
    like a fresh repo: a blank default branch plus the `sciencehands/team-setup`
    branch and its setup PR, waiting for a human to review the seeded `team.json`
    and merge — which is also what turns the roster workflow on, since GitHub runs
    workflows from the default branch only.

    What this does guarantee is that the PR *can* be merged in one click. See
    ``_rebase_scaffold_branch``: the default branch is seconds old at this point,
    and anything that moves it before the PR is merged makes the merge fail on
    ``TEAM.md``/``team.json`` or on ``Base branch was modified``.
    """
    # The reset owns lifecycle_lock and its own reset_hold, so it installs
    # directly; the held-repo guard in initialize_team_on_repo is for startup.
    from sciencehands.app.team_setup import _initialize_team_on_repo

    report.scaffold_installed = _initialize_team_on_repo(
        repo, token, log=lambda m: log(f"  {m}")
    )
    if not report.scaffold_installed:
        report.warnings.append("team scaffolding was not installed")
        return

    prs = _gh_json(
        ["pr", "list", "--repo", repo, "--head", SCAFFOLD_BRANCH, "--state", "open",
         "--json", "number"],
        [],
    ) or []
    if not prs:
        # The installer no-ops when the workflow is already on the default branch or
        # a setup PR is already open; after a wipe neither can be true, so an absent
        # PR means the install did not land. Say so rather than passing silently.
        report.scaffold_installed = False
        report.warnings.append(
            f"no open PR from {SCAFFOLD_BRANCH} — the scaffolding is not installed; "
            "check the installer output above"
        )
        return

    report.scaffold_pr = prs[0]["number"]
    if _rebase_scaffold_branch(repo, default_branch, log) is None:
        report.warnings.append(
            f"could not confirm setup PR #{report.scaffold_pr} is based on the "
            f"current {default_branch}; it may need a rebase before it merges"
        )

    report.scaffold_mergeable = _pr_mergeable(repo, report.scaffold_pr)
    if report.scaffold_mergeable is True:
        log(f"  setup PR #{report.scaffold_pr} is open and merges cleanly")
    elif report.scaffold_mergeable is False:
        report.warnings.append(
            f"setup PR #{report.scaffold_pr} still reports conflicts — resolve them "
            "before merging, or re-run the reset"
        )
    else:
        log(
            f"  setup PR #{report.scaffold_pr} is open (GitHub has not finished "
            "computing mergeability)"
        )


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------


def reset_repo(
    repo: str,
    *,
    survey_result: Optional[RepoSurvey] = None,
    install_scaffold: bool = True,
    copy_from: Optional[CopySource] = None,
    log: Callable[[str], None] = print,
) -> ResetReport:
    with control.lifecycle_lock(repo):
        return _reset_repo(
            repo,
            survey_result=survey_result,
            install_scaffold=install_scaffold,
            copy_from=copy_from,
            log=log,
        )


def _reset_repo(
    repo: str,
    *,
    survey_result: Optional[RepoSurvey] = None,
    install_scaffold: bool = True,
    copy_from: Optional[CopySource] = None,
    log: Callable[[str], None] = print,
) -> ResetReport:
    """Reset ``repo`` to a blank default branch plus the ScienceHands scaffolding.

    With ``copy_from`` (see ``fetch_copy_source``) the default branch starts from
    that snapshot instead of a lone README; everything else is unchanged.

    Does NOT prompt — callers confirm first. Ordering matters twice over: local
    agents are torn down before anything is touched on GitHub (a live agent would
    push into the wipe), and content is cleared before the scaffolding goes in, or
    the wipe would take the scaffolding with it.

    Holds the repo's run-control at ``stopped`` for the duration and restores the
    latest desired mode on success. A failed reset leaves a visible reset hold.
    """
    if "/" not in repo:
        raise ResetError(f"expected OWNER/REPO, got {repo!r}")
    token = os.environ.get("GH_TOKEN") or ""
    # the CLI calls ensure_token(repo) before calling reset_repo, so GH_TOKEN
    # should be set.
    if not token:
        ensure_token(repo)
        token = os.environ["GH_TOKEN"]
    s = survey_result or survey(repo)
    report = ResetReport()

    can_force_push = s.can_force_push
    if can_force_push is None:
        can_force_push = _force_push_allowed(repo, s.default_branch, log)
    if not can_force_push:
        report.reset_pr_url = _open_reset_pull_request(
            repo, s.default_branch, token, log, copy_from=copy_from
        )
        report.copied_from = copy_from.label if copy_from else None
        report.warnings.append(
            "the default branch cannot be force-pushed; a human must approve and "
            f"merge the reset PR: {report.reset_pr_url}. No destructive cleanup "
            "or scaffold installation was performed."
        )
        return report

    # Reset owns lifecycle effects, not operator requests. Its hold overrides
    # issue modes without replacing them or restoring an old control snapshot.
    control.set_reset_hold(repo, "active")

    try:
        log("Stopping live agent sessions…")
        report.sessions_stopped = stop_sessions(repo, log)
        # Then whatever Docker still has that the registry never mentioned.
        report.containers_reaped = reap_containers(repo, log)
        discard_queued_work(repo)

        # Every agent on this repo is down now, so retiring their persisted
        # conversations here cannot race a runner still writing the store.
        log("Retiring persisted conversation state…")
        report.conversations_retired = retire_conversations(repo, log)

        # Before anything else moves on GitHub: a render run still in flight would
        # push generated files into the wipe, and a stale queued one would hold the
        # concurrency group the fresh setup's first run needs.
        log("Cancelling unfinished workflow runs…")
        report.workflow_runs_cancelled, _ = _clear_workflow_runs(repo, log, delete=False)

        log("Deleting discussions…")
        report.discussions_deleted = _delete_discussions(repo, log)

        log("Closing pull requests…")
        report.prs_closed = _close_prs(repo, log)

        log("Wiping the default branch…")
        _wipe_default_branch(repo, s.default_branch, token, log, copy_from=copy_from)
        report.default_branch_wiped = True
        report.copied_from = copy_from.label if copy_from else None

        # After the wipe, so a stale sciencehands/team-setup branch cannot make
        # the installer think the scaffolding is already pending.
        if s.other_branches:
            log("Deleting other branches…")
            report.branches_deleted = _delete_branches(repo, s.other_branches, log)

        # Issues go after the wipe. render_team.yaml runs on issue events, so
        # deleting them earlier started fresh renders of the old tree between the
        # cancel pass above and the wipe. Once the default branch holds no
        # workflow, those events have nothing to run.
        log("Clearing issues…")
        report.issues_deleted, report.issues_closed = _purge_issues(repo, log)

        # After the wipe and the issue and branch deletions: none of those start a
        # run any more (the workflow is gone), so this clears what is left.
        log("Clearing workflow runs…")
        more_cancelled, report.workflow_runs_deleted = _clear_workflow_runs(repo, log)
        report.workflow_runs_cancelled += more_cancelled

        if install_scaffold:
            log("Installing team scaffolding…")
            _install_scaffold(repo, s.default_branch, token, report, log)
    except BaseException:
        control.set_reset_hold(repo, "failed")
        log(f"Reset incomplete; {repo} remains held. Completed work is not rolled back; see step logs above.")
        raise
    else:
        control.discard_resume_work(repo)
        control.set_reset_hold(repo, "")

    return report


def render_report(repo: str, r: ResetReport) -> str:
    if r.reset_pr_url:
        lines = [
            f"Reset pending human approval: {repo}",
            f"  reset PR              {r.reset_pr_url}",
            "  default branch wiped  no",
            "  destructive cleanup   deferred until the PR is merged",
        ]
        if r.copied_from:
            lines.append(f"  content in reset PR   {r.copied_from}")
        for w in r.warnings:
            lines.append(f"  WARNING: {w}")
        return "\n".join(lines)

    lines = [
        f"Reset complete: {repo}",
        f"  sessions stopped      {len(r.sessions_stopped)}"
        + (f"  [{', '.join(r.sessions_stopped)}]" if r.sessions_stopped else ""),
        f"  containers reaped     {len(r.containers_reaped)}"
        + (
            f"  [{', '.join(_short_container(c) for c in r.containers_reaped)}]"
            if r.containers_reaped
            else ""
        ),
        f"  conversations retired {len(r.conversations_retired)}"
        + (f"  [{', '.join(r.conversations_retired)}]" if r.conversations_retired else ""),
        f"  discussions deleted   {r.discussions_deleted}",
        f"  issues deleted        {r.issues_deleted}",
        f"  issues closed         {r.issues_closed}",
        f"  PRs closed            {r.prs_closed}",
        f"  branches deleted      {r.branches_deleted}",
        f"  workflow runs         {r.workflow_runs_deleted} deleted"
        + (f", {r.workflow_runs_cancelled} cancelled first" if r.workflow_runs_cancelled else ""),
        f"  default branch wiped  {'yes' if r.default_branch_wiped else 'no'}",
        *([f"  content copied from   {r.copied_from}"] if r.copied_from else []),
        "  scaffolding           "
        + (
            f"setup PR #{r.scaffold_pr} open, "
            + {True: "merges cleanly", False: "CONFLICTING"}.get(
                r.scaffold_mergeable, "mergeability still pending"
            )
            if r.scaffold_pr
            else "not installed"
        ),
    ]
    for w in r.warnings:
        lines.append(f"  WARNING: {w}")
    return "\n".join(lines)
