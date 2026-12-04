#!/usr/bin/env python3
"""
ScienceHands Daemon — polls GitHub REST API, routes triggers to Co-Advisor
and Co-Solver agent sessions running in tmux.

Architecture:
  - Poller loop detects new issues, comments, PRs, tags (unchanged from v1)
  - SessionManager routes each trigger to the correct agent role/instance
  - Agent sessions run persistently in tmux, receiving messages via inbox files
  - Cosolver concurrency is capped (default: 2 simultaneous)
"""

from __future__ import annotations

import argparse
import atexit
import importlib.util
import json
import os
import shutil
import sys
import time
from datetime import datetime, timezone
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set

import requests

from sciencehands import github_host as ghhost
from sciencehands import paths
from sciencehands.app import transcript
from sciencehands.app.data_models import AgentSession, Trigger, SessionStatus, AgentRole
from sciencehands.app import control, file_state
from sciencehands.github import _strip_token_usage_footer
from sciencehands.app.session_manager import (
    RecoveryRequired,
    SessionHeld,
    SessionManager,
    SessionRegistry,
    role_owned_by,
    run_root,
    stop_agent_containers,
    trigger_to_dict,
    trigger_from_dict,
    tmux_session_exists,
    tmux_kill_session,
)
from sciencehands.app.actions import execute_actions, scan_all_outboxes
from sciencehands.app.trigger_access import TriggerAccessPolicy
from sciencehands.app.trigger_rate_limit import TriggerRateLimiter
from sciencehands.app.heartbeat import (
    load_heartbeat_config,
    maybe_build_heartbeat_trigger,
)
from sciencehands.app.role_config import (
    load_transcripts_enabled,
    load_max_swe_agents,
    load_role_config,
    require_max_cosolvers,
)

# How often to print the cross-session token usage table. Matches the per-runner
# write cadence in base_runner.py (TOKEN_USAGE_LOG_INTERVAL_S).
AGGREGATED_TOKEN_USAGE_LOG_INTERVAL_S = 60.0
#: The checkout root, or None when pip-installed. Used only by the two places that
#: are *about* running from a checkout — the developer overlay and the team
#: auto-install — both of which already skip cleanly when it is absent.
PROJECT_ROOT = paths.repo_root()
ACTIVE_TEAM_FILENAME = "_active_team.json"


def _maybe_auto_install_team(
    *,
    cwd: Optional[Path] = None,
    repo_root: Optional[Path] = None,
) -> None:
    """Materialize the selected team into the local ScienceHands tree."""
    variation_id = os.getenv("SCIENCEHANDS_TEAM")
    if not variation_id:
        print(
            "[daemon] SCIENCEHANDS_TEAM not set; skipping team overlay auto-install",
            file=sys.stderr,
        )
        return
    try:
        source_root = repo_root or PROJECT_ROOT
        if source_root is None:
            print(
                "[daemon] not running from a checkout; skipping team overlay "
                "auto-install",
                file=sys.stderr,
            )
            return
        source_root = Path(source_root).resolve()
        current_dir = (cwd or Path.cwd()).resolve()
        if source_root != current_dir and not (source_root / "sciencehands").is_dir():
            print(
                "[daemon] not a repo checkout or the repo isn't mounted here; "
                "skipping team overlay auto-install",
                file=sys.stderr,
            )
            return

        package_root = source_root / "sciencehands"
        installer_path = (
            source_root
            / "third_party"
            / "sciencehands-awesome-contrib"
            / "scripts"
            / "unpack_sciencehands.py"
        )
        if not package_root.is_dir() or not installer_path.is_file():
            print(
                "[daemon] sciencehands-awesome-contrib not found; skipping team "
                "overlay auto-install",
                file=sys.stderr,
            )
            return

        active_team_path = package_root / ACTIVE_TEAM_FILENAME
        if active_team_path.is_file():
            active_team = json.loads(active_team_path.read_text(encoding="utf-8"))
            if active_team.get("variation_id") == variation_id:
                print(
                    f"[daemon] team variation '{variation_id}' already installed; skipping",
                    file=sys.stderr,
                )
                return

        spec = importlib.util.spec_from_file_location(
            "unpack_sciencehands", installer_path
        )
        if spec is None or spec.loader is None:
            return
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.install(None, variation_id, package_root, "copy")
        print(f"[daemon] auto-installed team variation '{variation_id}' -> {package_root}")
    except Exception as e:  # noqa: BLE001
        print(
            f"[daemon] SCIENCEHANDS_TEAM auto-install failed ({e}); "
            "continuing with whatever is already on disk",
            file=sys.stderr,
        )


def _log_aggregated_token_usage(session_mgr) -> None:
    """Print a per-session token usage table by reading each active session's
    usage.json snapshot (written by base_runner._log_token_usage).

    Sessions whose runners haven't written a snapshot yet are listed with
    'n/a'. Stale snapshots (>5 min old) get an age tag so an operator can tell
    a session has gone quiet. All exceptions are caught — this is best-effort
    observability and must never break the daemon loop.
    """
    try:
        active = session_mgr.registry.all_active()
        if not active:
            return

        totals = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "reasoning_tokens": 0,
            "cost": 0.0,
        }
        rows: List[str] = []
        now = time.time()
        for s in active:
            sid = s.session_id
            role = s.role.value if hasattr(s.role, "value") else str(s.role)
            repo = s.repo
            usage_file = Path(s.workspace_dir or "") / "usage.json"
            if not s.workspace_dir or not usage_file.exists():
                # Distinguish "runner has spun up and is mid-turn" from
                # "no runner at all" by peeking at the status sidecar.
                marker = "(no snapshot yet)"
                if s.workspace_dir:
                    status_file = Path(s.workspace_dir) / "status.json"
                    if status_file.exists():
                        try:
                            st = json.loads(status_file.read_text()).get("status", "")
                            if st:
                                marker = f"(no LLM completion yet, runner status={st})"
                        except (json.JSONDecodeError, OSError):
                            pass
                rows.append(f"  {sid:32s} {role:10s} {repo:28s}  {marker}")
                continue
            try:
                snap = json.loads(usage_file.read_text())
            except (json.JSONDecodeError, OSError) as e:
                rows.append(
                    f"  {sid:32s} {role:10s} {repo:28s}  (snapshot read error: {e})"
                )
                continue
            c = snap.get("combined", {})
            for k in totals:
                totals[k] += c.get(k, 0) if k != "cost" else c.get("cost", 0.0)
            age_s = max(0, int(now - snap.get("ts", now)))
            # Always show the age. >5min flags as stale; otherwise inline.
            age_tag = f"  (age {age_s}s, STALE)" if age_s > 300 else f"  (age {age_s}s)"
            zero_combined = (
                c.get("prompt_tokens", 0) == 0
                and c.get("completion_tokens", 0) == 0
                and c.get("cost", 0.0) == 0.0
            )
            if zero_combined:
                # Empty/zero snapshot — most often a leftover stub, or the
                # very first write before a real LLM call landed. Distinguish
                # from a real "all zeros" row so the operator doesn't think
                # the system is broken.
                rows.append(
                    f"  {sid:32s} {role:10s} {repo:28s}  "
                    f"(snapshot present but empty — awaiting first LLM completion){age_tag}"
                )
            else:
                rows.append(
                    f"  {sid:32s} {role:10s} {repo:28s}  "
                    f"p={c.get('prompt_tokens',0):<7d} c={c.get('completion_tokens',0):<5d} "
                    f"cr={c.get('cache_read_tokens',0):<7d} cw={c.get('cache_write_tokens',0):<6d} "
                    f"r={c.get('reasoning_tokens',0):<5d} $={c.get('cost',0.0):.4f}{age_tag}"
                )

            # Surface the per-LLM split (agent vs. condenser) when present so
            # operators can tell at a glance whether condensation is firing.
            # base_runner._log_token_usage writes this map keyed by usage_id.
            per_llm = snap.get("per_llm") or {}
            if isinstance(per_llm, dict) and len(per_llm) > 1:
                for uid, r in per_llm.items():
                    short_uid = uid if len(uid) <= 60 else uid[:57] + "..."
                    rows.append(
                        f"      ↳ {short_uid:60s}  "
                        f"p={r.get('prompt_tokens',0):<7d} "
                        f"c={r.get('completion_tokens',0):<5d} "
                        f"cr={r.get('cache_read_tokens',0):<7d} "
                        f"cw={r.get('cache_write_tokens',0):<6d} "
                        f"r={r.get('reasoning_tokens',0):<5d} "
                        f"$={r.get('cost',0.0):.4f}"
                    )

        print(f"[{utc_now_iso()}] token usage across {len(active)} active session(s):")
        for line in rows:
            print(line)
        print(
            f"  ----- TOTAL                                                   "
            f"p={totals['prompt_tokens']:<7d} c={totals['completion_tokens']:<5d} "
            f"cr={totals['cache_read_tokens']:<7d} cw={totals['cache_write_tokens']:<6d} "
            f"r={totals['reasoning_tokens']:<5d} $={totals['cost']:.4f}"
        )
    except Exception as e:
        print(f"[aggregated token usage log failed] {e!r}")


# ----------------------------
# Config
# ----------------------------

TEAM_DISCUSSION_TITLE = "Team Roster and Discussion"
"""Name of the pinned GitHub Discussion the coadvisor uses for team management"""

MENTION_DEFAULT = "@sciencehands"
"""Default mention string that triggers actions when found in comments"""

TAG_DEFAULT = "sciencehands"
"""Default label/tag name that triggers actions when found on issues or PRs"""

DEBUG = True
"""Global debug flag; controls verbose logging output"""


# ----------------------------
# Utility Functions
# ----------------------------


def dbg(msg: str) -> None:
    """
    Print a debug message with ISO timestamp if DEBUG flag is enabled.
    """
    if DEBUG:
        print(f"[{utc_now_iso()}] [debug] {msg}")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_iso(s: str) -> datetime:
    """
    Parse ISO 8601 datetime string from GitHub API responses.
    """
    # GitHub: 2026-02-11T22:35:31Z
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    return datetime.fromisoformat(s)


def contains_mention(text: Optional[str], mention: str) -> bool:
    """
    Check if text contains a mention string (case-insensitive).
    """
    return mention.lower() in (text or "").lower()


def label_matches_sciencehands(name: str, tag: str) -> bool:
    """
    Check if a label name matches the sciencehands tag pattern.
    """
    n = (name or "").strip().lower()
    t = (tag or "").strip().lower()
    return n == t or t in n


# ----------------------------
# GitHub REST Client
# ----------------------------


class GitHubClient:
    """
    Wrapper for GitHub REST API v3 with bearer token authentication.

    Handles HTTP requests to GitHub, error checking, rate limit tracking,
    and debug logging.

    Attributes:
        api_base: Base URL for GitHub API (default: https://api.github.com)
        timeout_s: Timeout for HTTP requests in seconds
        session: Persistent requests.Session for connection pooling

    Example:
        >>> gh = GitHubClient("https://api.github.com", token="ghp_...")
        >>> issues = gh.get("/repos/owner/repo/issues")
    """

    def __init__(self, api_base: str, token: str, timeout_s: float = 15.0):
        """
        Initialize GitHub API client with authentication.

        Args:
            api_base: Base URL for GitHub API (default: https://api.github.com)
            token: the GitHub App installation token to authenticate with
            timeout_s: HTTP request timeout in seconds (default: 15.0)

        Raises:
            ValueError: If token is empty or invalid
        """
        self.api_base = api_base.rstrip("/")
        self.timeout_s = timeout_s
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "User-Agent": "sciencehands-local-daemon",
            }
        )

    def set_token(self, token: str) -> None:
        """Swap the token used for subsequent requests.

        The Authorization header is baked into the session at construction, so a
        rotated GitHub App installation token (which expires hourly) must be
        pushed in here or the daemon keeps sending the expired one.
        """
        self.session.headers["Authorization"] = f"Bearer {token}"

    def get(self, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
        """
        Make a GET request to GitHub API endpoint.

        Args:
            path: API endpoint path (e.g., "/repos/owner/repo/issues")
            params: Optional query parameters as dict

        Returns:
            Parsed JSON response body

        Raises:
            RuntimeError: If status code is not 200

        Example:
            >>> gh.get("/repos/owner/repo/issues", params={"state": "open"})
            [{'id': 123, 'title': 'Bug report', ...}, ...]
        """
        url = f"{self.api_base}{path}"
        t0 = time.time()
        r = self.session.get(url, params=params, timeout=self.timeout_s)
        dt_ms = int((time.time() - t0) * 1000)
        if DEBUG:
            rl_rem = r.headers.get("X-RateLimit-Remaining")
            rl_lim = r.headers.get("X-RateLimit-Limit")
            dbg(
                f"GET {path} params={params} -> {r.status_code} {dt_ms}ms rate={rl_rem}/{rl_lim}"
            )
        if r.status_code != 200:
            raise RuntimeError(f"GitHub GET {path} failed: {r.status_code} {r.text}")
        return r.json()

    def get_raw(self, path: str, params: Optional[Dict[str, Any]] = None) -> requests.Response:
        """Like get() but returns the raw Response without raising, for status inspection."""
        url = f"{self.api_base}{path}"
        return self.session.get(url, params=params, timeout=self.timeout_s)

    def graphql(self, query: str, variables: Optional[Dict[str, Any]] = None) -> Any:
        """
        Execute a GraphQL query against the GitHub GraphQL API.

        Required for GitHub Discussions, which are not available via REST.

        Args:
            query: GraphQL query or mutation string
            variables: Optional variable dict

        Returns:
            Parsed `data` field from the GraphQL response

        Raises:
            RuntimeError: On HTTP error or GraphQL errors in the response
        """
        url = ghhost.graphql_url_for(self.api_base)
        payload: Dict[str, Any] = {"query": query}
        if variables:
            payload["variables"] = variables
        t0 = time.time()
        r = self.session.post(url, json=payload, timeout=self.timeout_s)
        dt_ms = int((time.time() - t0) * 1000)
        if DEBUG:
            rl_rem = r.headers.get("X-RateLimit-Remaining")
            rl_lim = r.headers.get("X-RateLimit-Limit")
            dbg(f"GraphQL -> {r.status_code} {dt_ms}ms rate={rl_rem}/{rl_lim}")
        if r.status_code != 200:
            raise RuntimeError(f"GitHub GraphQL failed: {r.status_code} {r.text}")
        result = r.json()
        if "errors" in result:
            raise RuntimeError(f"GitHub GraphQL errors: {result['errors']}")
        return result.get("data")

    def post(self, path: str, payload: Dict[str, Any]) -> Any:
        """
        Make a POST request to GitHub API endpoint.

        Args:
            path: API endpoint path (e.g., "/repos/owner/repo/issues/1/comments")
            payload: JSON body to send

        Returns:
            Parsed JSON response body

        Raises:
            RuntimeError: If status code is not 200 or 201

        Example:
            >>> gh.post("/repos/owner/repo/issues/1/comments",
            ...         {"body": "Thanks for the PR!"})
            {'id': 456, 'body': 'Thanks for the PR!', ...}
        """
        url = f"{self.api_base}{path}"
        t0 = time.time()
        r = self.session.post(url, json=payload, timeout=self.timeout_s)
        dt_ms = int((time.time() - t0) * 1000)
        if DEBUG:
            rl_rem = r.headers.get("X-RateLimit-Remaining")
            rl_lim = r.headers.get("X-RateLimit-Limit")
            dbg(f"POST {path} -> {r.status_code} {dt_ms}ms rate={rl_rem}/{rl_lim}")
        if r.status_code not in (200, 201):
            raise RuntimeError(f"GitHub POST {path} failed: {r.status_code} {r.text}")
        return r.json()


# ----------------------------
# Poller state (JSON) — same as v1
# ----------------------------


def load_state(path: Path) -> Dict[str, Any]:
    """
    Load daemon state from JSON file, or create default state if missing.

    State tracks watermarks (for pagination) and seen items (for idempotency).

    State Structure:
        {
            "version": 1,
            "watermarks": {
                "issues_created_after": ISO timestamp or None,
                "prs_created_after": ISO timestamp or None,
                "issue_comments_after": ISO timestamp or None,
                "review_comments_after": ISO timestamp or None,
                "tags_checked_at": ISO timestamp or None
            },
            "seen": {
                "issue_ids": [list of int IDs],
                "pr_ids": [list of int IDs],
                "comment_ids": [list of int IDs],
                "review_comment_ids": [list of int IDs],
                "tag_refs": [list of ref strings]
            },
            "meta": {
                "created_at": ISO timestamp,
                "updated_at": ISO timestamp
            }
        }

    Args:
        path: Path to state file

    Returns:
        Parsed state dict (or default state if file doesn't exist)
    """
    def _default_state() -> Dict[str, Any]:
        return {
            "version": 2,
            "watermarks": {
                "issues_created_after": None,
                "prs_created_after": None,
                "issue_comments_after": None,
                "review_comments_after": None,
                "tags_checked_at": None,
            },
            "seen": {
                "issue_ids": [],
                "pr_ids": [],
                "comment_ids": [],
                "review_comment_ids": [],
                "tag_refs": [],
                "discussion_comment_ids": [],
            },
            "team_discussion_id": None,
            "team_discussion_number": None,
            "meta": {"created_at": utc_now_iso(), "updated_at": utc_now_iso()},
        }

    if not path.exists():
        return _default_state()
    raw = path.read_text().strip()
    if not raw:
        return _default_state()
    try:
        state = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"state file {path} is corrupt and cannot be parsed as JSON: {exc}\n"
            f"Delete or fix it, then restart."
        ) from exc
    # Migrate older state files that lack team management keys
    state["seen"].setdefault("discussion_comment_ids", [])
    # NOTE: deliberately no setdefault for "closed_issue_numbers" — its absence is
    # the "never primed" signal that makes poll_closed_issues snapshot silently on
    # the first cycle after an upgrade, instead of replaying every past closure.
    state.setdefault("team_discussion_id", None)
    state.setdefault("team_discussion_number", None)
    state.setdefault("team_discussion_checked_at", None)
    return state


def _refresh_work_boundary(state: Dict[str, Any], ctl: control.ControlState) -> None:
    if state.get("work_generation", 0) != ctl.work_generation:
        for key in ("team_discussion_id", "team_discussion_number", "team_discussion_checked_at"):
            state[key] = None
        state["work_generation"] = ctl.work_generation


def save_state(path: Path, state: Dict[str, Any]) -> None:
    """
    Save daemon state to JSON file atomically.

    Uses a temporary file and atomic rename to ensure data consistency
    even if the daemon crashes mid-write.

    Args:
        path: Path to state file
        state: State dict to save
    """
    state.setdefault("meta", {})
    state["meta"]["updated_at"] = utc_now_iso()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True))
    tmp.replace(path)


# ----------------------------
# Polling functions (unchanged from v1)
# ----------------------------


def get_self_login(gh: GitHubClient, *, honor_env_identity: bool = True) -> str:
    """
    Fetch the authenticated user's GitHub login name.
    Used to filter out comments made by the daemon itself (to avoid
    responding to our own messages).

    Args:
        gh: GitHubClient instance

    Returns:
        Login name of authenticated user (e.g., "bot-username")
    """
    if honor_env_identity:
        bot_login = (os.getenv("SCIENCEHANDS_BOT_LOGIN") or "").strip()
        if bot_login:
            return bot_login

        app_slug = (os.getenv("SCIENCEHANDS_APP_SLUG") or "").strip()
        if app_slug:
            return f"{app_slug}[bot]"

    # PATs and OAuth tokens → /user. GitHub App installation tokens do not
    # support /user, so if we cannot determine an identity from env we fall back
    # to an empty login instead of crashing the daemon.
    r = gh.get_raw("/user")
    if r.status_code == 200:
        return (r.json().get("login") or "").strip()
    dbg(f"get_self_login: /user failed with {r.status_code}; self-login filtering disabled")
    return ""


def _is_transcript_issue(issue_obj: Dict[str, Any]) -> bool:
    """Whether this issue is a ScienceHands transcript.

    Transcripts exist for humans to read; agents must never be triggered by one.
    Checked by label, which every poller payload already carries — no extra call.
    """
    return any(
        (lbl or {}).get("name", "").lower() == transcript.LABEL
        for lbl in (issue_obj.get("labels") or [])
    )


def issue_has_sciencehands_label(issue_obj: Dict[str, Any], tag: str) -> bool:
    """
    Check if an issue or PR has a label matching the sciencehands tag.

    Args:
        issue_obj: Issue/PR object from GitHub API
        tag: Tag pattern to match (e.g., "sciencehands")

    Returns:
        True if any label matches the tag pattern

    Example:
        >>> issue = {"labels": [{"name": "sciencehands"}, {"name": "bug"}]}
        >>> issue_has_sciencehands_label(issue, "sciencehands")
        True
    """
    labels = issue_obj.get("labels") or []
    for lab in labels:
        name = lab.get("name") if isinstance(lab, dict) else None
        if name and label_matches_sciencehands(name, tag):
            return True
    return False


def poll_new_issues_created_with_label(
    gh: GitHubClient,
    repo: str,
    tag: str,
    mention: str,
    state: Dict[str, Any],
) -> List[Trigger]:
    """
    Poll for newly created issues with the specified label or mention in body.

    Uses watermark to fetch only issues created after the last poll.
    Skips PRs (REST /issues endpoint includes PRs).

    Args:
        gh: GitHubClient instance
        repo: Repository in "owner/repo" format
        tag: Label tag to trigger on (e.g., "sciencehands")
        mention: Mention string to trigger on (e.g., "@sciencehands")
        state: Daemon state dict (modified in place)

    Returns:
        List of Trigger objects for newly created labeled issues
    """
    owner, name = repo.split("/", 1)
    seen_issue_ids: Set[int] = set(state["seen"].get("issue_ids", []))
    after = state["watermarks"].get("issues_created_after")

    issues = gh.get(
        f"/repos/{owner}/{name}/issues",
        params={"state": "all", "sort": "created", "direction": "desc", "per_page": 50},
    )

    triggers: List[Trigger] = []
    newest_created: Optional[str] = after

    for it in issues:
        if "pull_request" in it:
            continue
        issue_id = it.get("id")
        created_at = it.get("created_at")
        if not issue_id or not created_at:
            continue
        if newest_created is None or parse_iso(created_at) > parse_iso(newest_created):
            newest_created = created_at
        if after and parse_iso(created_at) <= parse_iso(after):
            break
        if issue_id in seen_issue_ids:
            continue
        if _is_transcript_issue(it):
            # Machine-written for humans. Its body quotes agent messages verbatim,
            # so an @-mention inside one would otherwise open a session about the
            # transcript of a session.
            state["seen"].setdefault("issue_ids", []).append(issue_id)
            seen_issue_ids.add(issue_id)
            continue
        if issue_has_sciencehands_label(it, tag) or contains_mention(
            it.get("body") or "", mention
        ):
            number = it.get("number")
            triggers.append(
                Trigger(
                    kind="issue_created",
                    url=it.get("html_url") or "",
                    title=f"Issue #{number} {it.get('title', '')}".strip(),
                    body=it.get("body"),
                    actor=(it.get("user") or {}).get("login"),
                    author_association=it.get("author_association"),
                    key=str(issue_id),
                    repo=repo,
                    number=number,
                    is_user_mention=contains_mention(it.get("body") or "", mention),
                )
            )
            seen_issue_ids.add(issue_id)
            state["seen"].setdefault("issue_ids", []).append(issue_id)

    if newest_created:
        state["watermarks"]["issues_created_after"] = newest_created
    return triggers


def poll_new_prs_created_with_label(
    gh: GitHubClient,
    repo: str,
    tag: str,
    state: Dict[str, Any],
    mention: str = "@sciencehands",
) -> List[Trigger]:
    """
    Poll for newly created pull requests with the specified label.

    Uses watermark to fetch only PRs created after the last poll.
    Note: PR labels are stored on the associated issue object.

    Args:
        gh: GitHubClient instance
        repo: Repository in "owner/repo" format
        tag: Label tag to trigger on (e.g., "sciencehands")
        state: Daemon state dict (modified in place)
        mention: Mention to retain for recovery notices, not a PR routing condition.

    Returns:
        List of Trigger objects for newly created labeled PRs
    """
    owner, name = repo.split("/", 1)
    seen_pr_ids: Set[int] = set(state["seen"].get("pr_ids", []))
    after = state["watermarks"].get("prs_created_after")

    prs = gh.get(
        f"/repos/{owner}/{name}/pulls",
        params={"state": "all", "sort": "created", "direction": "desc", "per_page": 50},
    )

    triggers: List[Trigger] = []
    newest_created: Optional[str] = after

    for pr in prs:
        pr_id = pr.get("id")
        created_at = pr.get("created_at")
        number = pr.get("number")
        if not pr_id or not created_at or not number:
            dbg(f"Skipping PR with missing id/created_at/number: {pr}")
            continue
        if newest_created is None or parse_iso(created_at) > parse_iso(newest_created):
            newest_created = created_at
        if after and parse_iso(created_at) < parse_iso(after):
            dbg(f"Reached PRs created before watermark ({after}), stopping PR polling")
            break
        if pr_id in seen_pr_ids:
            dbg(f"Already saw PR id {pr_id}, skipping")
            continue
        issue_obj = gh.get(f"/repos/{owner}/{name}/issues/{number}")
        if issue_has_sciencehands_label(issue_obj, tag):
            triggers.append(
                Trigger(
                    kind="pr_created",
                    url=pr.get("html_url") or "",
                    title=f"PR #{number} {pr.get('title', '')}".strip(),
                    body=pr.get("body"),
                    actor=(pr.get("user") or {}).get("login"),
                    author_association=pr.get("author_association"),
                    key=str(pr_id),
                    repo=repo,
                    number=number,
                    is_user_mention=contains_mention(pr.get("body") or "", mention),
                )
            )
            seen_pr_ids.add(pr_id)
            state["seen"].setdefault("pr_ids", []).append(pr_id)

    if newest_created:
        state["watermarks"]["prs_created_after"] = newest_created
    return triggers


def poll_issue_and_pr_issue_comments(
    gh: GitHubClient,
    repo: str,
    tag: str,
    mention: str,
    self_login: str,
    state: Dict[str, Any],
) -> List[Trigger]:
    """
    Poll for new comments on issues and PRs (uses /issues/comments endpoint).

    Triggers if:
      - Comment contains the mention (e.g., "@sciencehands"), OR
      - Parent issue/PR has the label AND comment author != self

    Args:
        gh: GitHubClient instance
        repo: Repository in "owner/repo" format
        tag: Label tag to trigger on (e.g., "sciencehands")
        mention: Mention string to trigger on (e.g., "@sciencehands")
        self_login: Authenticated user's login (to filter own comments)
        state: Daemon state dict (modified in place)

    Returns:
        List of Trigger objects for new comments
    """
    owner, name = repo.split("/", 1)
    seen_comment_ids: Set[int] = set(state["seen"].get("comment_ids", []))
    after = state["watermarks"].get("issue_comments_after")

    params: Dict[str, Any] = {"sort": "created", "direction": "desc", "per_page": 50}
    if after:
        params["since"] = after

    comments = gh.get(f"/repos/{owner}/{name}/issues/comments", params=params)
    triggers: List[Trigger] = []
    newest_created: Optional[str] = after

    for c in comments:
        cid = c.get("id")
        created_at = c.get("created_at")
        body = c.get("body") or ""
        user = (c.get("user") or {}).get("login")

        if not cid or not created_at:
            continue
        if newest_created is None or parse_iso(created_at) > parse_iso(newest_created):
            newest_created = created_at
        if cid in seen_comment_ids:
            continue
        if user and user.lower() == self_login.lower():
            state["seen"].setdefault("comment_ids", []).append(cid)
            seen_comment_ids.add(cid)
            continue

        issue_url = c.get("issue_url")
        if not issue_url:
            state["seen"].setdefault("comment_ids", []).append(cid)
            seen_comment_ids.add(cid)
            continue

        issue_path = issue_url.replace(gh.api_base, "")
        parent = gh.get(issue_path)
        number = parent.get("number")
        parent_html = parent.get("html_url") or ""
        parent_title = parent.get("title") or ""
        is_pr = "pull_request" in parent

        if _is_transcript_issue(parent):
            # Gate the whole trigger, not just the labelled branch: the existing
            # condition fires on a bare mention even from the bot, and transcript
            # bodies carry verbatim agent text.
            state["seen"].setdefault("comment_ids", []).append(cid)
            seen_comment_ids.add(cid)
            continue

        mentioned = contains_mention(body, mention)
        labeled = issue_has_sciencehands_label(parent, tag)
        should_trigger = mentioned or (
            labeled and user and user.lower() != self_login.lower()
        )

        if should_trigger:
            kind = (
                "mention_comment"
                if mentioned
                else ("pr_comment" if is_pr else "issue_comment")
            )
            triggers.append(
                Trigger(
                    kind=kind,
                    url=parent_html or (c.get("html_url") or ""),
                    title=f"{'PR' if is_pr else 'Issue'} #{number} {parent_title}".strip(),
                    body=body,
                    actor=user,
                    author_association=c.get("author_association"),
                    key=str(cid),
                    repo=repo,
                    number=number,
                )
            )

        state["seen"].setdefault("comment_ids", []).append(cid)
        seen_comment_ids.add(cid)

    if newest_created:
        state["watermarks"]["issue_comments_after"] = newest_created
    return triggers


def poll_pr_review_comments(
    gh: GitHubClient,
    repo: str,
    tag: str,
    mention: str,
    self_login: str,
    state: Dict[str, Any],
) -> List[Trigger]:
    """
    Poll for new review comments on PRs (inline diff comments).

    Uses /pulls/comments endpoint for inline code review comments.

    Triggers if:
      - Comment contains the mention (e.g., "@sciencehands"), OR
      - Parent PR has the label AND comment author != self

    Args:
        gh: GitHubClient instance
        repo: Repository in "owner/repo" format
        tag: Label tag to trigger on (e.g., "sciencehands")
        mention: Mention string to trigger on (e.g., "@sciencehands")
        self_login: Authenticated user's login (to filter own comments)
        state: Daemon state dict (modified in place)

    Returns:
        List of Trigger objects for new review comments
    """
    owner, name = repo.split("/", 1)
    seen_ids: Set[int] = set(state["seen"].get("review_comment_ids", []))
    after = state["watermarks"].get("review_comments_after")

    params: Dict[str, Any] = {"sort": "created", "direction": "desc", "per_page": 50}
    if after:
        params["since"] = after

    comments = gh.get(f"/repos/{owner}/{name}/pulls/comments", params=params)
    triggers: List[Trigger] = []
    newest_created: Optional[str] = after

    for c in comments:
        cid = c.get("id")
        created_at = c.get("created_at")
        body = c.get("body") or ""
        user = (c.get("user") or {}).get("login")

        if not cid or not created_at:
            continue
        if newest_created is None or parse_iso(created_at) > parse_iso(newest_created):
            newest_created = created_at
        if cid in seen_ids:
            continue
        if user and user.lower() == self_login.lower():
            state["seen"].setdefault("review_comment_ids", []).append(cid)
            seen_ids.add(cid)
            continue

        pr_url = c.get("pull_request_url")
        if not pr_url:
            state["seen"].setdefault("review_comment_ids", []).append(cid)
            seen_ids.add(cid)
            continue

        pr_path = pr_url.replace(gh.api_base, "")
        pr = gh.get(pr_path)
        number = pr.get("number")
        pr_html = pr.get("html_url") or ""
        pr_title = pr.get("title") or ""

        owner_name, repo_name = repo.split("/", 1)
        issue_obj = gh.get(f"/repos/{owner_name}/{repo_name}/issues/{number}")
        labeled = issue_has_sciencehands_label(issue_obj, tag)

        mentioned = contains_mention(body, mention)
        should_trigger = mentioned or (
            labeled and user and user.lower() != self_login.lower()
        )

        if should_trigger:
            kind = "mention_comment" if mentioned else "pr_comment"
            triggers.append(
                Trigger(
                    kind=kind,
                    url=pr_html or (c.get("html_url") or ""),
                    title=f"PR #{number} {pr_title}".strip(),
                    body=body,
                    actor=user,
                    author_association=c.get("author_association"),
                    key=str(cid),
                    repo=repo,
                    number=number,
                    review_comment_id=c.get("in_reply_to_id") or cid,
                )
            )

        state["seen"].setdefault("review_comment_ids", []).append(cid)
        seen_ids.add(cid)

    if newest_created:
        state["watermarks"]["review_comments_after"] = newest_created
    return triggers


def poll_sciencehands_git_tags(
    gh: GitHubClient,
    repo: str,
    tag: str,
    state: Dict[str, Any],
) -> List[Trigger]:
    """
    Poll for new Git tags matching the sciencehands pattern.

    Detects newly created Git tags whose name contains the tag pattern
    (e.g., "sciencehands" or "sciencehands-v1.0").

    Args:
        gh: GitHubClient instance
        repo: Repository in "owner/repo" format
        tag: Tag pattern to match (e.g., "sciencehands")
        state: Daemon state dict (modified in place)

    Returns:
        List of Trigger objects for newly created matching tags
    """
    owner, name = repo.split("/", 1)
    seen_refs: Set[str] = set(state["seen"].get("tag_refs", []))

    tags = gh.get(f"/repos/{owner}/{name}/tags", params={"per_page": 100}) or []
    triggers: List[Trigger] = []

    for t in tags:
        tag_name = t.get("name") or ""
        if not tag_name:
            continue
        if not label_matches_sciencehands(tag_name, tag):
            continue
        ref_key = f"refs/tags/{tag_name}"
        if ref_key in seen_refs:
            continue

        sha = (t.get("commit") or {}).get("sha")
        triggers.append(
            Trigger(
                kind="tag_created",
                url=f"{ghhost.web_url()}/{repo}/releases/tag/{tag_name}",
                title=f"New tag {tag_name} ({sha[:7] if sha else ''})".strip(),
                body=None,
                actor=None,
                key=ref_key,
                repo=repo,
                number=None,
            )
        )
        state["seen"].setdefault("tag_refs", []).append(ref_key)
        seen_refs.add(ref_key)

    return triggers


# ----------------------------
# Team management polling
# ----------------------------


#: How long a cached team-discussion number is trusted before it is resolved
#: again. `reset-repo` opens a NEW discussion and the old one may be deleted, so
#: the cache cannot be trusted forever — but re-resolving on every 10s poll would
#: spend a GraphQL call a poll on something that changes almost never.
DISCUSSION_RECHECK_SECONDS = 300


def _resolve_team_discussion(gh: GitHubClient, repo: str) -> Optional[Dict[str, Any]]:
    """Look up the team discussion by title, newest first.

    Raises on transport failure, and returns None only when the repo genuinely
    has no discussion with this title — the caller needs to tell those apart,
    because one is a reason to keep the cache and the other is not.
    """
    owner, name = repo.split("/", 1)
    query = """
    query($owner: String!, $repo: String!) {
      repository(owner: $owner, name: $repo) {
        discussions(first: 50, orderBy: {field: UPDATED_AT, direction: DESC}) {
          nodes { id number title url }
        }
      }
    }
    """
    data = gh.graphql(query, {"owner": owner, "repo": name})
    nodes = (data or {}).get("repository", {}).get("discussions", {}).get("nodes", [])
    for node in nodes:
        if node.get("title") == TEAM_DISCUSSION_TITLE:
            return {"id": node["id"], "number": node["number"]}
    return None


def _find_team_discussion(
    gh: GitHubClient, repo: str, state: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    """The 'Team Roster and Discussion' to poll, re-resolved periodically.

    Resolving again — rather than probing the cached number — is what makes this
    correct for every way the cache goes stale: `reset-repo` opens a replacement,
    the old discussion is deleted, or it is renamed. A probe of the cached number
    cannot distinguish "deleted" from "could not reach GitHub", and guessing
    wrong in that direction is what silently swallows every @-mention.
    """
    cached_id = state.get("team_discussion_id")
    cached_number = state.get("team_discussion_number")
    checked_at = state.get("team_discussion_checked_at")
    if cached_id and cached_number and checked_at is not None:
        age = (datetime.now(timezone.utc) - parse_iso(checked_at)).total_seconds()
        if age < DISCUSSION_RECHECK_SECONDS:
            return {"id": cached_id, "number": cached_number}

    try:
        resolved = _resolve_team_discussion(gh, repo)
    except Exception as e:
        # Could not reach GitHub. That is not evidence the cache is wrong, so
        # keep polling what we have rather than going dark.
        dbg(f"_find_team_discussion error: {e}")
        return (
            {"id": cached_id, "number": cached_number}
            if cached_id and cached_number
            else None
        )

    if resolved is None:
        # The repo really has no discussion by this title. Drop the cache so a
        # replacement is picked up as soon as it is created.
        if cached_number:
            print(
                f"[discussion] #{cached_number} is gone and no "
                f"'{TEAM_DISCUSSION_TITLE}' exists; nothing to poll",
                flush=True,
            )
        state["team_discussion_id"] = None
        state["team_discussion_number"] = None
        state["team_discussion_checked_at"] = None
        return None

    if cached_number and resolved["number"] != cached_number:
        print(
            f"[discussion] team discussion moved #{cached_number} -> "
            f"#{resolved['number']} (the repo was re-scaffolded); polling the new one",
            flush=True,
        )
    elif not cached_number:
        dbg(f"found team discussion #{resolved['number']}")

    state["team_discussion_id"] = resolved["id"]
    state["team_discussion_number"] = resolved["number"]
    state["team_discussion_checked_at"] = utc_now_iso()
    return resolved


def poll_team_discussion_comments(
    gh: GitHubClient, repo: str, self_login: str, state: Dict[str, Any],
    mention: str = MENTION_DEFAULT,
) -> List[Trigger]:
    """
    Poll the pinned 'Team Roster and Discussion' for new comments.

    Only comments that contain the mention string (e.g. "@sciencehands") are
    routed as triggers to the coadvisor. Plain discussion replies that don't
    mention @sciencehands are ignored.

    Args:
        gh: GitHubClient instance
        repo: Repository in "owner/repo" format
        self_login: Authenticated user's login (to filter own comments)
        state: Daemon state dict (modified in place)
        mention: Mention string to trigger on (e.g. "@sciencehands")

    Returns:
        List of Trigger objects for new discussion comments containing the mention
    """
    discussion = _find_team_discussion(gh, repo, state)
    if not discussion:
        dbg("team discussion not found — skipping discussion poll")
        return []

    seen_ids: set = set(state["seen"].get("discussion_comment_ids", []))
    owner, name = repo.split("/", 1)

    # Fetch top-level comments AND their (one-level-deep) replies. GitHub Discussions
    # only nest one level, so each comment's `replies` covers all in-thread replies.
    query = """
    query($owner: String!, $repo: String!, $number: Int!) {
      repository(owner: $owner, name: $repo) {
        discussion(number: $number) {
          comments(last: 20) {
            nodes {
              id
              body
              createdAt
              author { login }
              authorAssociation
              replies(last: 50) {
                nodes {
                  id
                  body
                  createdAt
                  author { login }
                  authorAssociation
                }
              }
            }
          }
        }
      }
    }
    """
    try:
        data = gh.graphql(
            query, {"owner": owner, "repo": name, "number": discussion["number"]}
        )
        comments = (
            (data or {})
            .get("repository", {})
            .get("discussion", {})
            .get("comments", {})
            .get("nodes", [])
        )
    except Exception as e:
        # A deleted discussion fails exactly like this, and `reset-repo` deletes
        # it. Expire the cached number so the next poll looks the discussion up
        # by title instead of trusting the dead number for the rest of the
        # recheck window (a mention went unanswered for minutes after a reset).
        # A network blip costs one extra lookup, and the lookup keeps the cache
        # if it fails too.
        dbg(f"poll_team_discussion_comments error: {e}")
        state["team_discussion_checked_at"] = None
        return []

    triggers: List[Trigger] = []
    disc_url = f"{ghhost.web_url()}/{repo}/discussions/{discussion['number']}"

    # Flatten top-level comments and their replies into one stream of
    # (node_id, reply_target_id, node). `node_id` is the actual comment/reply id
    # (used for dedup and the trigger key)
    incoming: List[tuple] = []
    for comment in comments:
        top_id = comment.get("id")
        if top_id:
            incoming.append((top_id, top_id, comment))
        for reply in (comment.get("replies") or {}).get("nodes", []) or []:
            rid = reply.get("id")
            if rid:
                incoming.append((rid, top_id, reply))

    for node_id, reply_target_id, node in incoming:
        if not node_id or node_id in seen_ids:
            continue

        author = (node.get("author") or {}).get("login") or ""
        seen_ids.add(node_id)
        state["seen"].setdefault("discussion_comment_ids", []).append(node_id)

        if author.lower() == self_login.lower():
            continue

        body = _strip_token_usage_footer(node.get("body") or "")
        if not contains_mention(body, mention):
            continue

        triggers.append(
            Trigger(
                kind="discussion_comment",
                url=disc_url,
                title=f"Team Discussion comment from {author}",
                body=body,
                actor=author,
                author_association=node.get("authorAssociation"),
                key=f"disc_comment_{node_id}",
                repo=repo,
                number=discussion["number"],
                # Top-level comment to reply to (valid replyToId), so a reply to a
                # thread is posted back into that same thread.
                discussion_comment_id=reply_target_id,
            )
        )

    return triggers


def poll_closed_issues(
    gh: GitHubClient, repo: str, state: Dict[str, Any]
) -> List[Trigger]:
    """
    Poll for issues that have been closed since the last cycle.

    Closing an Issue is how a human signals the work is done, but a cosolver is
    (repo, issue)-scoped and otherwise keeps idling forever. Each newly-closed
    Issue yields an ``issue_closed`` trigger, handled out-of-band by
    ``SessionManager.handle_issue_closed`` (stop the cosolver + tell the
    coadvisor) rather than routed like a normal GitHub trigger.

    Issues already closed when the daemon first started are snapshotted silently
    by prime_state_from_now, so a fresh daemon does not replay history.

    Args:
        gh: GitHubClient instance
        repo: Repository in "owner/repo" format
        state: Daemon state dict (modified in place)

    Returns:
        List of issue_closed Trigger objects
    """
    owner, name = repo.split("/", 1)
    try:
        issues = (
            gh.get(
                f"/repos/{owner}/{name}/issues",
                params={
                    "state": "closed",
                    "per_page": 100,
                    "sort": "updated",
                    "direction": "desc",
                },
            )
            or []
        )
    except Exception as e:
        dbg(f"poll_closed_issues fetch error: {e}")
        return []

    # Absent key = never primed (e.g. upgrading an existing daemon): snapshot the
    # current closures silently so we don't replay the repo's whole history.
    first_run = state["seen"].get("closed_issue_numbers") is None
    seen: List[int] = state["seen"].setdefault("closed_issue_numbers", [])
    seen_set = set(seen)
    triggers: List[Trigger] = []

    for issue in issues:
        if "pull_request" in issue:
            continue  # PRs share the issues endpoint; closing a PR is not this event
        number = issue.get("number")
        if not number or number in seen_set:
            continue
        seen_set.add(number)
        seen.append(number)
        if first_run:
            continue
        triggers.append(
            Trigger(
                kind="issue_closed",
                url=issue.get("html_url") or "",
                title=f"Issue #{number} closed: {issue.get('title', '')}".strip(),
                body=issue.get("title") or "",
                actor=(issue.get("closed_by") or {}).get("login"),
                key=f"issue_closed_{number}",
                repo=repo,
                number=number,
            )
        )
    return triggers


def _retire_closed_issues(
    gh: GitHubClient,
    repo: str,
    state: Dict[str, Any],
    session_mgr: SessionManager,
    *,
    dry_run: bool,
) -> None:
    for closed_t in poll_closed_issues(gh, repo, state):
        if dry_run:
            print(f"[dry-run] would retire cosolver for closed {closed_t.title}")
            continue
        if session_mgr.handle_issue_closed(repo, int(closed_t.number), closed_t.url):
            print(f"[{utc_now_iso()}] {closed_t.title} — cosolver retired")


def _verified_resume_sessions(
    gh: GitHubClient,
    repo: str,
    session_mgr: SessionManager,
    *,
    dry_run: bool = False,
) -> set[str]:
    """Return stopped sessions safe to restart after checking issue-scoped work."""
    state = control.read_control(repo)
    eligible = set(state.stopped_sessions)
    owner, name = repo.split("/", 1)
    cosolver_prefix = f"sh_cosolver_{control.repo_slug(repo)}__issue"

    for session_id in state.stopped_sessions:
        session = session_mgr.registry.get_by_id(session_id)
        issue_number = None
        if session is not None and session.role is AgentRole.COSOLVER:
            issue_number = session.issue_number
        if issue_number is None and (
            session is None or session.role is AgentRole.COSOLVER
        ) and session_id.startswith(cosolver_prefix):
            suffix = session_id[len(cosolver_prefix):]
            if suffix.isdigit():
                issue_number = int(suffix)
        if issue_number is None:
            continue
        if (
            state.effective(int(issue_number), session_id=session_id)
            is not control.RunMode.RUNNING
        ):
            continue

        try:
            issue = gh.get(f"/repos/{owner}/{name}/issues/{int(issue_number)}")
        except Exception as exc:
            eligible.discard(session_id)
            dbg(
                f"deferring restart of {session_id}: cannot verify issue state: {exc}"
            )
            continue

        if not isinstance(issue, dict) or issue.get("state") not in ("open", "closed"):
            eligible.discard(session_id)
            dbg(f"deferring restart of {session_id}: issue state is unknown")
        elif issue["state"] == "closed":
            if not dry_run:
                session_mgr.handle_issue_closed(
                    repo, int(issue_number), issue.get("html_url") or ""
                )
            eligible.discard(session_id)

    return eligible


def ensure_advisor_label_on_issues(
    gh: GitHubClient, repo: str, label: str, state: Dict[str, Any]
) -> int:
    """Auto-labeling (opt-in): apply ``label`` to open Issues and PRs so the human
    advisor is automatically looped in on every team Issue and its associated PRs.

    Only active when ``SCIENCEHANDS_HUMAN_ADVISOR_AUTO_LABEL`` is set. Idempotent;
    creates the label once and then applies it to any open Issue or PR missing it.
    Returns the count of newly labeled items.
    """
    owner, name = repo.split("/", 1)
    if not state.get("advisor_label_ensured"):
        try:
            gh.post(
                f"/repos/{owner}/{name}/labels",
                {"name": label, "color": "0075ca",
                 "description": "ScienceHands human advisor (Alex)"},
            )
        except RuntimeError as e:
            if "422" not in str(e) and "already_exists" not in str(e):
                print(f"[{utc_now_iso()}] advisor: could not create label '{label}': {e}")
        state["advisor_label_ensured"] = True

    issues = gh.get(
        f"/repos/{owner}/{name}/issues", params={"state": "open", "per_page": 100}
    ) or []
    labeled = 0
    for it in issues:
        names = [(lbl or {}).get("name") for lbl in (it.get("labels") or [])]
        if label in names:
            continue
        try:
            gh.post(
                f"/repos/{owner}/{name}/issues/{it['number']}/labels", {"labels": [label]}
            )
            labeled += 1
        except RuntimeError as e:
            print(f"[{utc_now_iso()}] advisor: could not label Issue "
                  f"#{it.get('number')}: {e}")
    return labeled


# ----------------------------
# State priming (unchanged)
# ----------------------------


def _prime_discussion_comments(
    gh: GitHubClient,
    repo: str,
    state: Dict[str, Any],
) -> None:
    """
    Snapshot existing team discussion comment IDs into state to prevent replay.

    Fetches the most recent discussion comment IDs and marks them as seen, so
    they are not re-triggered on the first poll after startup. Safe to call
    multiple times; only appends IDs that are not already present.

    This is called both from prime_state_from_now (fresh-state path) and
    directly from main() as a belt-and-suspenders guard for the non-fresh case
    (e.g., migration from an older state file that predates discussion tracking,
    or when the initial priming failed due to a transient API error).

    Args:
        gh: GitHubClient instance
        repo: Repository in "owner/repo" format
        state: Daemon state dict (modified in place)
    """
    state.setdefault("team_discussion_id", None)
    state.setdefault("team_discussion_number", None)
    discussion = _find_team_discussion(gh, repo, state)
    if not discussion:
        dbg("_prime_discussion_comments: no team discussion found")
        return

    owner, name = repo.split("/", 1)
    # Snapshot top-level comments AND their replies so pre-existing in-thread
    # replies are not replayed as triggers on the first poll (mirrors the poll query).
    disc_query = """
    query($owner: String!, $repo: String!, $number: Int!) {
      repository(owner: $owner, name: $repo) {
        discussion(number: $number) {
          comments(last: 50) {
            nodes {
              id
              replies(last: 50) { nodes { id } }
            }
          }
        }
      }
    }
    """
    try:
        disc_data = gh.graphql(
            disc_query,
            {"owner": owner, "repo": name, "number": discussion["number"]},
        )
        disc_comments = (
            (disc_data or {})
            .get("repository", {})
            .get("discussion", {})
            .get("comments", {})
            .get("nodes", [])
        )
        state["seen"].setdefault("discussion_comment_ids", [])
        seen = state["seen"]["discussion_comment_ids"]
        snapshotted = 0
        for dc in disc_comments:
            for node_id in [dc.get("id")] + [
                r.get("id") for r in (dc.get("replies") or {}).get("nodes", []) or []
            ]:
                if node_id and node_id not in seen:
                    seen.append(node_id)
                    snapshotted += 1
        dbg(f"_prime_discussion_comments: snapshotted {snapshotted} comment/reply IDs")
    except Exception as e:
        dbg(f"_prime_discussion_comments error: {e}")


def prime_state_from_now(
    gh: GitHubClient,
    repo: str,
    state: Dict[str, Any],
) -> None:
    """
    Initialize daemon state to only trigger on NEW events after startup.

    This function:
      1. Sets all watermarks to the current time
      2. Snapshots all current issue/PR/comment/tag IDs as "seen"

    This ensures the daemon doesn't trigger on existing events when
    started for the first time. Use --backfill flag to disable this.
        gh: GitHubClient instance
        repo: Repository in "owner/repo" format
        state: Daemon state dict (modified in place)
    """
    owner, name = repo.split("/", 1)
    now = utc_now_iso()
    dbg(f"priming: setting watermarks to now={now}")

    state.setdefault("watermarks", {})
    state["watermarks"]["issue_comments_after"] = now
    state["watermarks"]["review_comments_after"] = now
    state["watermarks"]["issues_created_after"] = now
    state["watermarks"]["prs_created_after"] = now

    state.setdefault("seen", {})
    for key in (
        "issue_ids",
        "pr_ids",
        "comment_ids",
        "review_comment_ids",
        "tag_refs",
        "discussion_comment_ids",
        "closed_issue_numbers",
    ):
        state["seen"].setdefault(key, [])

    items = (
        gh.get(
            f"/repos/{owner}/{name}/issues",
            params={
                "state": "all",
                "sort": "updated",
                "direction": "desc",
                "per_page": 50,
            },
        )
        or []
    )
    for it in items:
        iid = it.get("id")
        if iid and iid not in state["seen"]["issue_ids"]:
            state["seen"]["issue_ids"].append(iid)

    # Snapshot already-closed issues (same window poll_closed_issues scans) so a
    # fresh daemon doesn't fire issue_closed for the repo's entire history.
    closed = (
        gh.get(
            f"/repos/{owner}/{name}/issues",
            params={
                "state": "closed",
                "sort": "updated",
                "direction": "desc",
                "per_page": 100,
            },
        )
        or []
    )
    for it in closed:
        if "pull_request" in it:
            continue
        number = it.get("number")
        if number and number not in state["seen"]["closed_issue_numbers"]:
            state["seen"]["closed_issue_numbers"].append(number)

    prs = (
        gh.get(
            f"/repos/{owner}/{name}/pulls",
            params={
                "state": "all",
                "sort": "updated",
                "direction": "desc",
                "per_page": 50,
            },
        )
        or []
    )
    for pr in prs:
        pid = pr.get("id")
        if pid and pid not in state["seen"]["pr_ids"]:
            state["seen"]["pr_ids"].append(pid)

    issue_comments = (
        gh.get(
            f"/repos/{owner}/{name}/issues/comments",
            params={"sort": "created", "direction": "desc", "per_page": 50},
        )
        or []
    )
    for c in issue_comments:
        cid = c.get("id")
        if cid and cid not in state["seen"]["comment_ids"]:
            state["seen"]["comment_ids"].append(cid)

    review_comments = (
        gh.get(
            f"/repos/{owner}/{name}/pulls/comments",
            params={"sort": "created", "direction": "desc", "per_page": 50},
        )
        or []
    )
    for c in review_comments:
        cid = c.get("id")
        if cid and cid not in state["seen"]["review_comment_ids"]:
            state["seen"]["review_comment_ids"].append(cid)

    tags = gh.get(f"/repos/{owner}/{name}/tags", params={"per_page": 100}) or []
    for t in tags:
        tag_name = t.get("name")
        if tag_name:
            ref_key = f"refs/tags/{tag_name}"
            if ref_key not in state["seen"]["tag_refs"]:
                state["seen"]["tag_refs"].append(ref_key)

    # Snapshot team discussion comments so we don't replay existing ones on startup
    _prime_discussion_comments(gh, repo, state)

    dbg(
        f"priming done: seen counts = { {k: len(v) for k, v in state['seen'].items()} }"
    )


# ----------------------------
# Trigger dispatch
# ----------------------------


def _build_runner_command(
    runner_script_path: str,
    session: Any,  # AgentSession
    trigger: Trigger,
    agent_role_config: Optional[str] = None,
    execution_environment: str = "default",
    is_main_role: bool = False,
) -> str:
    """
    This function gets called in response to a trigger in the poller.
    It is used to launch a tmux new agent session (a Co-Advisor, Co-Solver, or Default role (Solve)).
    The runner script is the business logic for the agent session.

    Build the python command for the runner, writing the trigger JSON to
    a file rather than passing it on the CLI (avoids shell quoting issues).

    Sessions are repo-scoped — no --issue or --parent-issue args.
    The trigger itself carries the issue number for context.

    For cosolvers, also writes task_description to a file and passes
    --task-description-file to avoid shell quoting issues with long text.
    """
    import os as _os
    import shlex

    ws_dir = str(run_root() / session.session_id)
    _os.makedirs(ws_dir, exist_ok=True)

    # Write trigger to a file
    trigger_file = _os.path.join(ws_dir, "initial_trigger.json")
    with open(trigger_file, "w") as f:
        json.dump(trigger_to_dict(trigger), f, indent=2)

    inbox_dir = _os.path.join(ws_dir, "inbox")
    role = session.role.value
    cmd_parts = [
        f"python {runner_script_path}",
        f"--role {role}",
        f"--repo {shlex.quote(str(session.repo))}",
        f"--execution-environment {execution_environment}",
        f"--trigger-file {trigger_file}",
        f"--workspace-dir {ws_dir}",
        f"--inbox-dir {inbox_dir}",
    ]
    # This is the daemon's main-role config, not a delegated session's config.
    # Omit it for delegates on both launch and resume so base_runner resolves
    # their own role config from the installed team's manifest.
    if is_main_role and agent_role_config:
        cmd_parts.insert(3, f"--agent-role-config {agent_role_config}")
    if is_main_role:
        cmd_parts.append("--is-main-role")
    # Lets the runner resolve `sciencehands pause --issue N` against itself.
    # Repo-scoped roles (coadvisor) have no issue and follow the repo-wide mode.
    if getattr(session, "issue_number", None) is not None:
        cmd_parts.append(f"--issue-number {int(session.issue_number)}")
    # The team Identity this instance embodies — injected into the
    # container so its GitHub comments can be signed with it. Absent for
    # generic cosolvers, swe-agents, and the coadvisor.
    # Quote identity/identity_class: they come from the (LLM-chosen) delegation
    # payload, so a stray space or shell metacharacter would otherwise break the
    # runner invocation or be an injection vector.
    if getattr(session, "identity", None):
        cmd_parts.append(f"--identity {shlex.quote(str(session.identity))}")
    # The capability template the instance is built from (specialization prompt/skills).
    if getattr(session, "identity_class", None):
        cmd_parts.append(f"--identity-class {shlex.quote(str(session.identity_class))}")
    # if task_description:
    #     # Write task to file to avoid shell quoting
    #     task_file = _os.path.join(ws_dir, "task_description.txt")
    #     with open(task_file, "w") as f:
    #         f.write(task_description)
    #     cmd_parts.append(f"--task-description-file {task_file}")

    return " ".join(cmd_parts)


def _sleep_watching_control(
    repo: str, seconds: float, current: control.ControlState
) -> None:
    """Sleep the poll interval in 1s slices, returning early on a control change.

    Keeps `sciencehands pause/stop/resume` responsive (~1s) without shortening
    the GitHub poll interval, which is what actually costs API quota.
    """
    baseline = current.to_dict()
    deadline = time.time() + max(1.0, seconds)
    while True:
        remaining = deadline - time.time()
        if remaining <= 0:
            return
        time.sleep(min(1.0, remaining))
        if control.read_control(repo).to_dict() != baseline:
            return


def reconcile_run_control(
    repo: str,
    session_mgr: SessionManager,
    runner_script_path: str,
    agent_role_config: str,
    execution_environment: str,
    dry_run: bool,
    *,
    allow_restarts: bool = True,
    resume_eligible_sessions: Optional[set[str]] = None,
) -> tuple:
    with control.lifecycle_lock(repo):
        session_mgr.registry.refresh()
        return _reconcile_run_control(
            repo, session_mgr, runner_script_path, agent_role_config,
            execution_environment, dry_run, allow_restarts,
            resume_eligible_sessions,
        )


def _reconcile_run_control(
    repo: str, session_mgr: SessionManager, runner_script_path: str,
    agent_role_config: str, execution_environment: str, dry_run: bool,
    allow_restarts: bool = True,
    resume_eligible_sessions: Optional[set[str]] = None,
) -> tuple:
    """Bring live sessions in line with the control file.

    Returns ``(state, replay_triggers)``. Runs once per poll cycle, before any
    polling, so a hold applied from another terminal takes effect before the
    daemon does anything else this tick.

    Division of labour: a *soft* hold is enacted by each runner itself
    (``conversation.pause()`` between agent steps — the daemon cannot reach into
    a running conversation), so here it is only registry bookkeeping. A *hard*
    hold is the daemon's job, because reaping the container and the tmux pane is
    exactly what SessionManager owns.
    """
    ctl = control.read_control(repo)
    owner_role = session_mgr.main_role
    sessions = [
        s for s in session_mgr.registry.sessions.values()
        if s.repo == repo and role_owned_by(s.role, owner_role)
    ]

    newly_stopped = []
    for sess in sessions:
        mode = ctl.effective(sess.issue_number, session_id=sess.session_id)
        alive = sess.status not in (SessionStatus.STOPPED, SessionStatus.CRASHED)
        if mode is control.RunMode.STOPPED or sess.session_id in ctl.pending_stops:
            if sess.session_id in ctl.completed_stops and sess.session_id not in ctl.pending_stops:
                continue
            if dry_run:
                print(f"[dry-run] would stop {sess.session_id} (control)")
                continue
            eligible = (
                sess.status is not SessionStatus.STOPPED
                or sess.session_id in ctl.stopped_sessions
            )
            control.record_pending_stop(repo, sess.session_id, resumable=eligible)
            session_mgr.stop_session(sess.session_id)
            control.record_stopped(repo, [sess.session_id], resumable=False)
            newly_stopped.append(sess.session_id)
            print(
                f"[{utc_now_iso()}] control: stopped {sess.session_id}, "
                f"current lifecycle state [{sess.status.value}]"
            )
        elif (
            mode is control.RunMode.PAUSED
            and alive
            and sess.status not in (SessionStatus.PAUSED, SessionStatus.STARTING)
        ):
            if not dry_run:
                session_mgr.mark_session_status(sess.session_id, SessionStatus.PAUSED)
            print(
                f"[{utc_now_iso()}] control: pausing {sess.session_id}, "
                f"current lifecycle state [{sess.status.value}]"
            )
        elif mode is control.RunMode.RUNNING and sess.status is SessionStatus.PAUSED:
            if not dry_run:
                session_mgr.mark_session_status(sess.session_id, SessionStatus.RUNNING)
            print(
                f"[{utc_now_iso()}] control: resumed {sess.session_id}, "
                f"current lifecycle state [{sess.status.value}]"
            )

    if newly_stopped:
        ctl = control.read_control(repo)

    if not allow_restarts:
        return ctl, []

    # Resume recorded work newest first; SWE tasks additionally need a targeted request.
    restarted = []

    def resume_order(sid: str) -> tuple[float, str]:
        session = session_mgr.registry.get_by_id(sid)
        return (-session.created_at if session is not None else float("inf"), sid)

    for sid in sorted(ctl.stopped_sessions, key=resume_order):
        if (
            resume_eligible_sessions is not None
            and sid not in resume_eligible_sessions
        ):
            continue
        sess = session_mgr.registry.get_by_id(sid)
        if sess is None:
            if sid.startswith(f"sh_{owner_role.value}_") or (
                owner_role is AgentRole.COADVISOR and sid.startswith(("sh_cosolver_", "sh_swe_", "sh_swe-agent_"))
            ):
                restarted.append(sid)
            continue
        if sess.repo != repo or not role_owned_by(sess.role, owner_role):
            continue
        if sess.role is AgentRole.SWE_AGENT and sid not in ctl.manual_resumes:
            print(
                f"[{utc_now_iso()}] control: leaving SWE session {sid} stopped; "
                "use resume --session-id to explicitly request a restart, or re-delegate the task"
            )
            continue
        if ctl.effective(sess.issue_number, session_id=sess.session_id) is not control.RunMode.RUNNING:
            continue
        if sid in ctl.pending_stops:
            raise RuntimeError(f"{sid} has incomplete teardown; request stop again before resuming")
        if dry_run:
            print(f"[dry-run] would restart {sid} (control)")
            continue
        try:
            session_mgr.check_session_capacity(sess)
        except SessionHeld as exc:
            print(f"[{utc_now_iso()}] control: deferred restart of {sid}: {exc}")
            continue
        # The session id is stable, so the restarted runner reuses the same host
        # workspace and conversation id and reloads its persisted history. Its
        # *container* is new, though — the clone under /workspace/project is not
        # host-mounted, so it died with the old container. The trigger body says so
        # rather than letting the agent assume its checkout is where it left it.
        trig = Trigger(
            kind="resumed",
            url="",
            title="Session resumed",
            body=(
                "This session was stopped by an operator running `sciencehands "
                "stop` and has now been resumed. If the conversation was not "
                "reset, its prior history is available; otherwise this is a fresh "
                "conversation. You are in a NEW container with a FRESH clone of "
                "the repo on its default branch, so any work you had not pushed "
                "before the stop is gone. Before continuing: check out the branch "
                "you were working on (`git fetch` first), confirm what actually "
                "landed on it, and re-read the Issue thread for anything that "
                "happened while you were stopped."
            ),
            actor="daemon:resume",
            key=f"resume_{sid}_{int(time.time())}",
            repo=repo,
            number=sess.issue_number,
        )
        runner_cmd = _build_runner_command(
            runner_script_path,
            sess,
            trig,
            agent_role_config=agent_role_config,
            execution_environment=execution_environment,
            is_main_role=(sid == session_mgr._main_session_id(repo)),
        )
        try:
            session_mgr.start_session(sess, runner_cmd)
        except SessionHeld as exc:
            print(f"[{utc_now_iso()}] control: deferred restart of {sid}: {exc}")
            continue
        restarted.append(sid)
        print(
            f"[{utc_now_iso()}] control: restarted {sid}, "
            f"current lifecycle state [{sess.status.value}]"
        )
    if restarted:
        control.clear_stopped(repo, restarted)

    replay = [] if dry_run or ctl.is_held() else [
        trigger_from_dict(d) for d in control.read_spool(repo, owner_role=owner_role.value)
    ]
    if replay:
        count = len(replay)
        noun = "trigger" if count == 1 else "triggers"
        print(
            f"[{utc_now_iso()}] control: replaying {count} queued {noun}, "
            f"current lifecycle state [{ctl.mode.value}]"
        )
    return ctl, replay


def dispatch_triggers(
    triggers: List[Trigger],
    session_mgr: SessionManager,
    runner_script_path: str,
    dry_run: bool,
    agent_role_config: str,
    execution_environment: str,
    control_state: Optional[control.ControlState] = None,
) -> None:
    seen_keys: set[str] = set()
    for trig in triggers:
        if trig.key in seen_keys:
            dbg(f"dispatch_triggers: dropping duplicate trigger key {trig.key!r}")
            continue
        seen_keys.add(trig.key)
        with control.lifecycle_lock(trig.repo):
            session_mgr.registry.refresh()
            _dispatch_triggers(
                [trig], session_mgr, runner_script_path, dry_run,
                agent_role_config, execution_environment, control_state,
            )


# (session_id, updated_at) pairs already warned about, so a blocked session is
# reported once per crash rather than on every poll that replays its work.
_recovery_warned: set[tuple[str, float]] = set()


def _warn_recovery_required(sess: AgentSession) -> None:
    """Tell the operator, without --debug, that work is parked on a crashed session.

    The daemon never relaunches a crashed session by itself, so its triggers stay
    queued and replay every poll. Without this the log shows only "replaying N
    queued triggers" and no session ever starts.
    """
    key = (sess.session_id, sess.updated_at)
    if key in _recovery_warned:
        return
    _recovery_warned.add(key)
    commands = control.recovery_commands(
        sess.repo, sess.session_id, issue_number=sess.issue_number, role=sess.role.value,
    )
    print(
        f"[{utc_now_iso()}] warning: {sess.session_id} is {sess.status.value}; "
        "new work for it stays queued until you recover it:\n"
        + "\n".join(f"  {line}" for line in commands)
    )


def _dispatch_triggers(
    triggers: List[Trigger], session_mgr: SessionManager, runner_script_path: str,
    dry_run: bool, agent_role_config: str, execution_environment: str,
    control_state: Optional[control.ControlState] = None,
) -> None:
    """
    Route each trigger through the SessionManager and take appropriate action:
      - create_and_send: start a new tmux session and send the trigger
      - send: deliver trigger to an existing session's inbox
      - queue: add to session's pending queue
    """
    for trig in triggers:
        try:
            decision = session_mgr.route_trigger(trig)
        except SessionHeld as exc:
            control.spool_triggers(
                trig.repo, [trigger_to_dict(trig)],
                owner_role=session_mgr.main_role.value,
            )
            if isinstance(exc, RecoveryRequired):
                _warn_recovery_required(exc.session)
            dbg(f"trigger {trig.key} awaits explicit session recovery: {exc}")
            continue

        if decision.rejected_reason:
            dbg(f"trigger {trig.key} rejected: {decision.rejected_reason}")
            if not dry_run:
                control.acknowledge_spool(trig.repo, [trig.key], owner_role=session_mgr.main_role.value)
            continue

        delivered = True
        for target in decision.targets:
            sess = target.session
            action = target.action

            if not dry_run and sess.role is AgentRole.COADVISOR:
                from sciencehands.app.recovery_notifications import track_trigger

                track_trigger(
                    Path(sess.workspace_dir) if sess.workspace_dir else run_root() / sess.session_id,
                    trig,
                )

            if action == "create_and_send":
                # A held repo starts no new sessions. The trigger cannot go to an
                # inbox (there is none yet) and the poller cursor has already
                # advanced past it, so spool it and replay on resume — otherwise
                # the work is silently dropped.
                if control.read_control(sess.repo).is_held(sess.issue_number, session_id=sess.session_id):
                    delivered = False
                    control.spool_triggers(trig.repo, [trigger_to_dict(trig)], owner_role=session_mgr.main_role.value)
                    dbg(
                        f"held: spooled {trig.key} instead of starting "
                        f"{sess.role.value} session {sess.session_id}"
                    )
                    continue
                if dry_run:
                    print(
                        f"[dry-run] would create {sess.role.value} session for {sess.repo}"
                    )
                    continue
                # is this session the main role session?
                is_main_role = sess.session_id == session_mgr._main_session_id(
                    trig.repo
                )
                runner_cmd = _build_runner_command(
                    runner_script_path,
                    sess,
                    trig,
                    agent_role_config=agent_role_config,
                    execution_environment=execution_environment,
                    is_main_role=is_main_role,
                )
                try:
                    session_mgr.start_session(sess, runner_cmd)
                except SessionHeld:
                    delivered = False
                    control.spool_triggers(trig.repo, [trigger_to_dict(trig)], owner_role=session_mgr.main_role.value)
                    continue
                dbg(f"created + started {sess.role.value} session {sess.session_id}")

            elif action == "send":
                if dry_run:
                    print(f"[dry-run] would send to {sess.session_id}")
                    continue
                session_mgr.send_message_to_session(sess, trig)

            elif action == "queue":
                session_mgr.queue_trigger(sess, trig)
                dbg(f"queued trigger on {sess.session_id}")
        if delivered and not dry_run:
            control.acknowledge_spool(trig.repo, [trig.key], owner_role=session_mgr.main_role.value)


# ----------------------------
# Main
# ----------------------------


def team_management_enabled_for_run(execution_environment_cfg: dict, dry_run: bool) -> bool:
    """Return whether team management setup should run for this daemon launch."""
    return bool(execution_environment_cfg.get("enable_team_management")) and not dry_run


TEAM_RENDER_APP_REQUIRED = (
    "team management needs the Team Renderer App, and SCIENCEHANDS_TEAM_RENDER_APP_ID is not "
    "set. Create it with `sciencehands github-app create --renderer --org OWNER` (or "
    "`--repo OWNER/REPO` on a personal account), or turn enable_team_management off."
)


def team_render_app_id(environ=os.environ) -> str:
    """The renderer App id; raises SystemExit when team management runs without one."""
    app_id = environ.get("SCIENCEHANDS_TEAM_RENDER_APP_ID", "").strip()
    if not app_id:
        raise SystemExit(f"error: {TEAM_RENDER_APP_REQUIRED}")
    return app_id


def require_discussions(repo: str, token: str, get=requests.get) -> None:
    """Raise SystemExit unless ``repo`` has GitHub Discussions turned on.

    Team management keeps the roster in a pinned discussion, which the
    render_team workflow creates. With Discussions off, that workflow fails in
    Actions where nobody is looking, and the coadvisor's discussion triggers
    never fire, so refuse to start instead.
    """
    try:
        r = get(
            f"{ghhost.api_base()}/repos/{repo}",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
            timeout=15,
        )
    except requests.RequestException as e:
        print(f"[{utc_now_iso()}] could not check whether {repo} has Discussions on: {e}")
        return
    if r.status_code != 200:
        print(
            f"[{utc_now_iso()}] could not check whether {repo} has Discussions on: "
            f"HTTP {r.status_code}"
        )
        return
    if (r.json() or {}).get("has_discussions") is False:
        raise SystemExit(
            f"error: team management needs GitHub Discussions, and they are off on {repo}. "
            f"Turn them on under Settings -> General -> Features -> Discussions "
            f"({ghhost.web_url()}/{repo}/settings), then start again. Or turn "
            "enable_team_management off in the role config."
        )


#: GitHub's prefix for App installation tokens. The only kind of ``GH_TOKEN`` the
#: daemon accepts without App settings.
PREMINTED_APP_TOKEN_PREFIX = "ghs_"


def setup_github_auth(repo: str):
    """Resolve the daemon's GitHub credentials: a GitHub App installation token.

    Mints a ~1h installation token from the App's private key
    (``SCIENCEHANDS_GH_APP_*``) and returns a manager that re-mints it before
    expiry. Each new token is published to the shared auth dir, whose *directory*
    is bind-mounted into agent containers — that is how already-running agents
    pick up a rotation without restarting.

    Without App settings, the only accepted credential is an installation token
    minted elsewhere and passed in ``GH_TOKEN`` (CI does this); it is used as is,
    with no manager. There is no personal-token fallback: the agents always act
    as an App's bot, never as a person.

    Returns ``(token, manager)``; ``manager`` is None for a pre-minted token.
    """
    from sciencehands.app.gh_app_auth import InstallationTokenManager, publish_agent_token

    auth_dir = Path(
        os.getenv("SCIENCEHANDS_AUTH_DIR", str(Path.home() / ".sciencehands_auth"))
    )
    token_file = auth_dir / "gh_token"

    mgr = InstallationTokenManager.from_env(repo=repo)
    if mgr is None:
        # An installation token minted elsewhere (CI's create-github-app-token step)
        # is still the App acting, so accept it. Only ``ghs_`` qualifies: personal
        # tokens (``ghp_``, ``github_pat_``, ``gho_``) would make agents act as a
        # person. Nothing re-mints it, so it lasts the token's ~1h lifetime.
        token = (os.getenv("GH_TOKEN") or "").strip()
        if not token.startswith(PREMINTED_APP_TOKEN_PREFIX):
            from sciencehands.settings import NO_GITHUB_APP_HELP

            raise RuntimeError(NO_GITHUB_APP_HELP)
        # A token file left by a previous App-auth run would shadow this token
        # inside agent containers (load_github_token prefers the file), so clear it.
        try:
            token_file.unlink(missing_ok=True)
            (auth_dir / "container" / "gh_token").unlink(missing_ok=True)
        except OSError:
            raise RuntimeError(f"Could not remove stale GitHub App token files in {auth_dir}")
        print(
            f"[{utc_now_iso()}] GitHub App auth: using the pre-minted installation "
            "token in GH_TOKEN (no App settings; not rotated, expires within ~1h)"
        )
        return token, None

    def _publish(tok: str) -> None:
        os.environ["GH_TOKEN"] = tok
        os.environ["GITHUB_TOKEN"] = tok
        publish_agent_token(auth_dir, tok)

    mgr.on_rotate = _publish
    token = mgr.current()
    print(
        f"[{utc_now_iso()}] GitHub App auth: installation {mgr.installation_id}, "
        f"token expires in {mgr.seconds_remaining() / 60:.0f} min "
        f"(published to {token_file})"
    )
    if not (os.getenv("SCIENCEHANDS_APP_SLUG") or os.getenv("SCIENCEHANDS_BOT_LOGIN")):
        # Installation tokens cannot call /user, so get_self_login would return ""
        # and the daemon would stop recognizing its OWN comments — it would answer
        # itself, and its own comments could confuse it into reacting to its own output.
        print(
            "[WARNING] Running as a GitHub App but neither SCIENCEHANDS_APP_SLUG nor "
            "SCIENCEHANDS_BOT_LOGIN is set. Self-comment filtering will be DISABLED "
            "(installation tokens can't call /user). Set SCIENCEHANDS_APP_SLUG=<app-slug>."
        )
    return token, mgr


def _remove_session_workspace(workspace: Path, log: Callable[[str], None]) -> None:
    try:
        shutil.rmtree(workspace)
        return
    except PermissionError:
        log(f"restoring ownership of container-written files in {workspace}")

    import subprocess
    from sciencehands import settings

    result = subprocess.run(
        [
            "docker", "run", "--rm", "--network", "none", "--user", "0:0",
            "--mount", f"type=bind,src={workspace},dst=/session",
            "--entrypoint", "/bin/sh",
            os.getenv("SCIENCEHANDS_AGENT_SERVER_IMAGE") or settings.DEFAULT_AGENT_SERVER_IMAGE,
            "-c", 'chown -hR "$1:$2" /session', "cleanup",
            str(os.getuid()), str(os.getgid()),
        ],
        capture_output=True, text=True, timeout=60,
    )
    if result.returncode:
        raise RuntimeError(
            f"Cannot restore workspace ownership in {workspace}: "
            f"{result.stderr.strip() or result.stdout.strip()}"
        )
    shutil.rmtree(workspace)


def clear_previous_sessions(repo: str, registry_path: Path) -> None:
    """Verify teardown before removing only this repo's rows and workspaces."""
    def log(msg: str) -> None:
        print(f"[{utc_now_iso()}] {msg}")

    from sciencehands.app import reset_repo

    with control.lifecycle_lock(repo):
        existing_hold = control.read_control(repo).reset_hold
        if existing_hold in ("active", "failed"):
            raise RuntimeError(f"{repo} has an incomplete reset; retry reset-repo before clearing sessions")
        control.set_reset_hold(repo, "clear-active")
        try:
            registry = SessionRegistry(registry_path)
            root = run_root().resolve()
            for session in registry.sessions.values():
                if session.repo == repo and session.workspace_dir:
                    workspace = Path(session.workspace_dir).resolve()
                    if workspace.parent != root or workspace.name != session.session_id:
                        raise RuntimeError(f"Refusing to clear unattributed workspace: {workspace}")
            reset_repo.stop_sessions(repo, log, registry=registry)
            stop_agent_containers(repo, log=log)
            reset_repo.discard_queued_work(repo, registry=registry)
            for key, session in list(registry.sessions.items()):
                if session.repo != repo:
                    continue
                workspace = Path(session.workspace_dir).resolve() if session.workspace_dir else root / session.session_id
                if workspace.parent != root or workspace.name != session.session_id:
                    raise RuntimeError(f"Refusing to clear unattributed workspace: {workspace}")
                if workspace.exists():
                    _remove_session_workspace(workspace, log)
                registry.remove(key)
            log(f"cleared sessions for {repo}; shared runtime metadata is retained")
        except BaseException:
            control.set_reset_hold(repo, "clear-failed")
            raise
        else:
            control.set_reset_hold(repo, "")


def normalize_repo_arg(repo: Optional[str], host: Optional[str] = None) -> str:
    """``owner/repo`` from ``--repo``, which may be a bare slug or a git URL.

    A URL on a different host than this deployment talks to is refused outright:
    polling github.com for a repo that lives on an enterprise instance would
    otherwise fail one API call at a time.
    """
    host = host or ghhost.github_host()
    raw = (repo or "").strip().rstrip("/")
    looks_like_url = "://" in raw or "@" in raw
    parsed = ghhost.parse_repo_url(raw) if looks_like_url else None
    if parsed:
        url_host, raw = parsed
        if url_host != host:
            raise RuntimeError(
                f"--repo is on {url_host} but this deployment talks to {host}. "
                f"Set {ghhost.HOST_ENV}={url_host}, or pass --repo OWNER/REPO."
            )
    elif looks_like_url:
        raise RuntimeError(
            f"--repo looks like a URL but couldn't parse it: {repo}\n"
            f"Use --repo OWNER/REPO format, e.g. --repo my-org/my-repo"
        )
    if "/" not in raw or raw.count("/") != 1:
        raise RuntimeError(
            f"--repo must be in OWNER/REPO format, got: '{raw}'\n"
            f"Example: --repo my-org/my-repo"
        )
    return raw


def access_gated(
    poll: Callable[[], List[Trigger]],
    policy: Optional[TriggerAccessPolicy],
    gh: GitHubClient,
    *,
    self_login: str,
    dry_run: bool,
) -> Callable[[], List[Trigger]]:
    """Wrap a poller so only triggers ``policy`` allows come out; no policy, no check."""
    if policy is None:
        return poll
    return lambda: policy.filter(poll(), gh, self_login=self_login, dry_run=dry_run)


def main() -> int:
    ap = argparse.ArgumentParser(description="ScienceHands multi-agent daemon")
    from sciencehands import settings

    try:
        settings.validate_numeric_values(os.environ)
    except ValueError as exc:
        ap.error(str(exc))
    for error in settings.choice_errors(os.environ):
        ap.error(error)
    ap.add_argument("--repo", type=str, default=None, help="OWNER/REPO")
    ap.add_argument("--interval", type=int, default=10)
    ap.add_argument(
        "--state",
        default=None,
        help="Poller state JSON (default: STATE_PATH, else one file per repo and role under the run root)",
    )
    ap.add_argument(
        "--mention", default=None
    )
    ap.add_argument("--tag", default=os.getenv("SCIENCEHANDS_TAG", TAG_DEFAULT))
    ap.add_argument(
        # Derived from SCIENCEHANDS_GITHUB_HOST; GITHUB_API_BASE still overrides.
        "--api-base", default=ghhost.api_base()
    )
    ap.add_argument(
        "--timeout",
        type=lambda value: settings.parse_numeric("REQUEST_TIMEOUT", value),
        default=settings.numeric_env("REQUEST_TIMEOUT"),
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        default=os.getenv("DRY_RUN", "0").lower() in ("1", "true", "yes"),
        help="Print actions instead of executing them",
    )
    ap.add_argument("--start-from-now", action="store_true", default=True)
    ap.add_argument("--backfill", action="store_true", default=False)
    ap.add_argument(
        "--agent-role-config",
        type=str,
        default=None,
        help="Path to the agent role config YAML file under sciencehands/agents/config/<role>/",
    )
    ap.add_argument(
        "--execution-environment",
        type=str,
        default="default",
        help="Agent execution environment to use from the role config YAML (e.g., 'default')",
    )
    ap.add_argument(
        "--agent-role",
        type=str,
        default="coadvisor",
        help="Main session role for repo-scoped polling. (Patrick: Disabling cosolver for now).",
    )
    ap.add_argument(
        "--runner-script",
        default=os.getenv(
            "SCIENCEHANDS_RUNNER_SCRIPT",
            str(Path(__file__).parent / "base_runner.py"),
        ),
        help="Path to the runner script launched in tmux",
    )
    ap.add_argument(
        "--session-registry",
        default=None,
        help="Session registry JSON (default: SCIENCEHANDS_SESSION_REGISTRY, else "
        "<run root>/repos/OWNER__REPO/sessions.json)",
    )
    ap.add_argument(
        "--debug",
        action="store_true",
        default=os.getenv("DEBUG", "0").lower() in ("1", "true", "yes"),
        help="Enable debug logging",
    )
    ap.add_argument(
        "--clear-sessions",
        action="store_true",
        default=False,
        help="Kill all tmux sessions and wipe the session registry before starting.",
    )
    args = ap.parse_args()

    global DEBUG
    DEBUG = bool(args.debug)
    if args.backfill:
        args.start_from_now = False

    _maybe_auto_install_team(repo_root=PROJECT_ROOT)

    if args.agent_role_config is None:
        from sciencehands.app.role_config import default_role_config_filename

        args.agent_role_config = default_role_config_filename(args.agent_role)

    inferred_from_git = False
    if not args.repo:
        # use `git` to get the current repo in owner/name format, if possible
        try:
            import subprocess

            result = subprocess.run(
                ["git", "config", "--get", "remote.origin.url"],
                capture_output=True,
                text=True,
                check=True,
            )
            # Normalized (and host-checked) together with an explicit --repo below.
            args.repo = result.stdout.strip()
            inferred_from_git = True
        except Exception as e:
            print(f"[{utc_now_iso()}] warning: could not infer repo from git: {e}")

    # Accept "owner/repo" or a git URL on this deployment's GitHub host.
    args.repo = normalize_repo_arg(args.repo)
    owner = ExitStack()
    owner.enter_context(control.daemon_lock(args.repo, args.agent_role))
    atexit.register(owner.close)
    if inferred_from_git:
        print(f"[{utc_now_iso()}] inferred repo from git: {args.repo}")

    # GitHub App installation token (rotating, ~1h) when configured, else a PAT.
    from sciencehands.app.gh_app_auth import GhAppAuthError

    try:
        token, token_mgr = setup_github_auth(args.repo)
    except GhAppAuthError as e:
        # A setup problem the message explains; a traceback would bury it.
        print(f"[{utc_now_iso()}] GitHub App auth failed: {e}", file=sys.stderr)
        return 1

    # --- Per-repo session registry and poller state ---
    # Each repo has its own files, so a daemon never loads, reports on or acts on
    # another repo's sessions or cached state. Rows of the old shared registry
    # move over on this repo's first start; the old shared poller state is left
    # alone (it does not record which repo it belongs to).
    if args.session_registry is None:
        args.session_registry = str(paths.session_registry_path(repo=args.repo))
        from sciencehands.app.session_manager import migrate_shared_registry

        shared_registry = paths.session_registry_path()
        moved = migrate_shared_registry(
            args.repo, Path(args.session_registry), shared_registry
        )
        if moved:
            print(
                f"[{utc_now_iso()}] [sessions] moved {moved} session(s) for {args.repo} "
                f"from {shared_registry} to {args.session_registry}"
            )
    if args.state is None:
        args.state = str(paths.daemon_state_path(repo=args.repo, role=args.agent_role))
        shared_state = paths.daemon_state_path()
        if not Path(args.state).exists() and shared_state.exists():
            print(
                f"[{utc_now_iso()}] [state] starting fresh poller state for {args.repo} "
                f"at {args.state}; the old shared {shared_state} is no longer read"
            )
    state_path = Path(os.path.expanduser(args.state))
    owner.enter_context(file_state.lock(Path(str(state_path) + ".owner.lock"), blocking=False))
    existing_state = load_state(state_path)
    if existing_state.get("repo") not in (None, args.repo) or existing_state.get("daemon_role") not in (None, args.agent_role):
        raise RuntimeError("Poller state belongs to another repo/role; use a distinct --state path")

    # --- Handle --clear-sessions /---
    if args.clear_sessions:
        with control.lifecycle_lock(args.repo):
            clear_previous_sessions(args.repo, Path(os.path.expanduser(args.session_registry)))
            if existing_state.get("repo") == args.repo and existing_state.get("daemon_role") == args.agent_role:
                state_path.unlink(missing_ok=True)
                print(f"[{utc_now_iso()}] cleared poller state (watermarks + seen IDs)")
            elif state_path.exists():
                print(f"[{utc_now_iso()}] retained unattributed legacy poller state")

    state = load_state(state_path)
    state["repo"] = args.repo
    state["daemon_role"] = args.agent_role
    _refresh_work_boundary(state, control.read_control(args.repo))

    # set
    state.setdefault("seen", {})
    state.setdefault("watermarks", {})

    # --- Session manager ---
    # TODO: Patrick - verify whether we want to re-enable cosolver role in the future
    assert args.agent_role in ("coadvisor", "simulated_research_advisor"), (
        "Only 'coadvisor' and 'simulated_research_advisor' are currently supported as the main role"
    )
    
    # max_cosolvers is sourced exclusively from the main role's config YAML
    # (no env var / CLI fallback). See sciencehands.app.role_config.
    role_cfg, role_cfg_path = load_role_config(args.agent_role, args.agent_role_config)
    max_cosolvers = require_max_cosolvers(role_cfg, role_cfg_path)
    max_swe_agents = load_max_swe_agents(role_cfg, role_cfg_path)

    # Track whether mention was provided explicitly on the CLI so the dynamic
    # simulated_research_advisor resolution below knows whether to override it.
    mention_from_cli = args.mention is not None

    # Resolve mention: explicit CLI flag > role-config default > env var > global default.
    # Roles like simulated_research_advisor set their own mention (e.g. "@alex") in the config so
    # they never accidentally respond to "@sciencehands" triggers.
    if args.mention is None:
        args.mention = (
            role_cfg.get("mention")
            or os.getenv("SCIENCEHANDS_MENTION", MENTION_DEFAULT)
        )

    # One-time, deterministic team-management setup. When the main role opts in
    # (`enable_team_management: true`), ensure the repo carries the team-roster
    # GitHub Action by opening a setup PR — done host-side with plain git/gh, not
    # via an agent session. Idempotent and best-effort, so it is safe on every
    # launch and never blocks the daemon from starting.
    execution_environment_cfg = (
        role_cfg.get(args.execution_environment, {}) if isinstance(role_cfg, dict) else {}
    )
    team_mgmt_enabled = bool(execution_environment_cfg.get("enable_team_management"))

    # Simulated research advisor auto-labeling (opt-in): when running as simulated_research_advisor and
    # SCIENCEHANDS_HUMAN_ADVISOR_AUTO_LABEL is set, apply args.tag to every open
    # Issue so Alex is automatically looped in without manual labeling.
    simulated_research_advisor_auto_label = (
        args.agent_role == "simulated_research_advisor"
        and os.getenv("SCIENCEHANDS_HUMAN_ADVISOR_AUTO_LABEL", "") not in ("", "0")
    )

    # Team-management heartbeat cadence (validated). Prime the first beat at
    # `time_to_first_heartbeat_minutes` after startup if not already scheduled
    # (persisted across restarts in poller state).
    transcripts_enabled = load_transcripts_enabled(role_cfg, role_cfg_path)
    heartbeat_cfg = load_heartbeat_config(role_cfg, role_cfg_path)
    if team_mgmt_enabled and state.get("heartbeat", {}).get("next_at") is None:
        hb_state = state.setdefault("heartbeat", {})
        now0 = time.time()
        hb_state["next_at"] = now0 + heartbeat_cfg.first_minutes * 60.0
        hb_state["window_start_at"] = now0

    if team_management_enabled_for_run(execution_environment_cfg, args.dry_run):
        from sciencehands.app.team_setup import initialize_team_on_repo

        render_app_id = team_render_app_id()
        require_discussions(args.repo, token)
        print(
            f"[{utc_now_iso()}] team management enabled; "
            f"ensuring team scaffold on {args.repo}…"
        )
        initialize_team_on_repo(args.repo, token)

        # Make sure the renderer App can bypass the repo's PR rule, so the render
        # workflow can update generated files on a protected default branch (the
        # agent account stays gated). No-ops when the token lacks admin.
        from sciencehands.app.team_protection import ensure_team_render_bypass

        # Writing a ruleset bypass requires repo admin. Prefer a dedicated
        # admin-scoped provisioning token so the agent-shared GH_TOKEN can stay
        # non-admin. This token is read ONLY here and is never injected into
        # agent containers — keep it in the daemon's host environment, NOT in
        # secrets.env (which is mounted into containers).
        provision_env = os.getenv(
            "SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN", ""
        ).strip()
        if provision_env:
            print(
                f"[{utc_now_iso()}] using dedicated provisioning token for "
                "team-render ruleset bypass"
            )
        with control.lifecycle_lock(args.repo):
            if not control.read_control(args.repo).is_held():
                ensure_team_render_bypass(
                    args.repo,
                    provision_env or token,
                    render_app_id,
                    api_base=args.api_base,
                )

    registry_path = Path(os.path.expanduser(args.session_registry))
    registry = SessionRegistry(path=registry_path)
    session_mgr = SessionManager(
        agent_role=args.agent_role,
        agent_role_config=args.agent_role_config,
        execution_environment=args.execution_environment,
        registry=registry,
        max_cosolvers=max_cosolvers,
        max_swe_agents=max_swe_agents,
        transcripts_enabled=transcripts_enabled,
    )

    # Reconcile tmux state on startup
    with control.lifecycle_lock(args.repo):
        registry.refresh()
        registry.reconcile_tmux(owner_role=session_mgr.main_role, repo=args.repo)

    gh = GitHubClient(api_base=args.api_base, token=token, timeout_s=args.timeout)
    # the poller needs to know the self login to filter out self-comments during polling
    # preventing infinite feedback loops.
    self_login = get_self_login(gh)
    if not self_login:
        print(
            f"[{utc_now_iso()}] warning: could not determine self login; "
            "self-comment filtering is disabled for this run"
        )

    # When simulated_research_advisor runs with a dedicated GitHub identity (HUMAN_ADVISOR_GH_TOKEN),
    # resolve the real GitHub username from that token and use it as the mention trigger.
    # This ensures mentions like "@Thes-Human" are picked up even when the config says
    # "@alex". Only activates when --mention was not passed explicitly on the CLI.
    if args.agent_role == "simulated_research_advisor" and not mention_from_cli:
        ha_token = os.getenv("HUMAN_ADVISOR_GH_TOKEN", "").strip()
        if ha_token:
            ha_gh = GitHubClient(api_base=args.api_base, token=ha_token, timeout_s=args.timeout)
            advisor_login = get_self_login(ha_gh, honor_env_identity=False)
            if advisor_login:
                args.mention = f"@{advisor_login}"
                # Also update self_login so the daemon filters its own advisor comments.
                self_login = advisor_login

    fresh = all(
        state.get("watermarks", {}).get(k) is None
        for k in (
            "issues_created_after",
            "prs_created_after",
            "issue_comments_after",
            "review_comments_after",
        )
    )
    if args.start_from_now and fresh:
        print(f"[{utc_now_iso()}] priming state (start-from-now)")
        # prime_state_from_now(gh, args.repo, state, per_page=args.per_page)
        prime_state_from_now(gh, args.repo, state)
        save_state(state_path, state)

    # Belt-and-suspenders: ensure discussion comment IDs are primed even when
    # the state is not "fresh" (e.g. migrated from an older state file that
    # pre-dates discussion comment tracking, or when the initial priming could
    # not find the discussion due to a transient API error). Without this,
    # restarting the daemon on a repo with a pre-existing discussion thread
    # causes all existing comments to replay as new triggers on the first poll.
    if args.start_from_now and not state["seen"].get("discussion_comment_ids"):
        print(f"[{utc_now_iso()}] priming team discussion comment IDs")
        _prime_discussion_comments(gh, args.repo, state)
        save_state(state_path, state)

    try:
        control.remember_repo(args.repo)
    except OSError as exc:
        print(
            f"[{utc_now_iso()}] warning: could not save last active repo {args.repo}: {exc}",
            file=sys.stderr,
        )
    print(f"[{utc_now_iso()}] ScienceHands multi-agent daemon started")
    print(f"  Repo: {args.repo}")
    print(f"  Interval: {args.interval}s")
    print(f"  Activates on: label~'{args.tag}', mention='{args.mention}'")
    print(f"  Self login: {self_login}")
    print(f"  Max cosolvers: {max_cosolvers}  (from {role_cfg_path})")
    print(f"  Dry run: {args.dry_run}")
    print(f"  Runner script: {args.runner_script}")

    # --- Active session status on startup ---
    print(session_mgr.get_session_status_report())

    # The setup PR's own "ACTION REQUIRED" line from team init has scrolled away by
    # now, so repeat it after the banner and every few minutes until it is merged.
    setup_reminder = None
    if team_management_enabled_for_run(execution_environment_cfg, args.dry_run):
        from sciencehands.app.team_setup_reminder import TeamSetupReminder

        setup_reminder = TeamSetupReminder(gh, args.repo)
        setup_reminder.check()

    last_agg_token_log_ts = 0.0
    # Start at 0 so the first cycle publishes immediately rather than waiting out
    # the interval — an operator who just started the daemon wants to see something.
    last_transcript_ts = 0.0
    ctl = control.read_control(args.repo)
    print(f"  Run control: {control.control_path(args.repo)} (mode={ctl.mode.value})")
    # The simulated research advisor and the agents answer each other in bursts;
    # throttling either side would stall the automated loop.
    advisor_mode = args.agent_role == AgentRole.SIMULATED_RESEARCH_ADVISOR.value
    rate_limiter = TriggerRateLimiter(
        0 if advisor_mode else int(settings.numeric_env("SCIENCEHANDS_TRIGGER_RATE_LIMIT"))
    )
    # The advisor daemon reads the agents' replies, which come from the App's bot
    # and, on another account, may not meet the minimum. It checks no one: the
    # filter is skipped, since even a NONE minimum is raised on a public repo.
    access_policy: Optional[TriggerAccessPolicy] = None
    if advisor_mode:
        print("  Who can trigger agents: anyone (simulated research advisor)")
    else:
        access_policy = TriggerAccessPolicy(
            args.repo, settings.choice_env("SCIENCEHANDS_TRIGGER_MIN_ASSOCIATION"),
        )
        print(
            f"  Who can trigger agents: {access_policy.minimum(gh)} or above"
            + (" (public repo: at least COLLABORATOR)" if access_policy.is_public(gh) else "")
        )
    print(
        "  Trigger rate limit: "
        + (f"{rate_limiter.limit} per user per minute" if rate_limiter.enabled
           else "off (simulated research advisor)" if advisor_mode else "off")
    )
    # Printed at startup and when it changes, not on every poll.
    last_session_count: Optional[int] = None
    while True:
        polled_work_saved = False
        triggers: List[Trigger] = []
        try:
            print(f"\n[{utc_now_iso()}] polling…")
            registry.refresh()

            # Local hard stops must progress even when GitHub authentication is
            # unavailable. Defer restarts until issue states can be verified.
            ctl, _ = reconcile_run_control(
                repo=args.repo,
                session_mgr=session_mgr,
                runner_script_path=args.runner_script,
                agent_role_config=args.agent_role_config,
                execution_environment=args.execution_environment,
                dry_run=args.dry_run,
                allow_restarts=False,
            )
            count = len(registry.sessions)
            if count != last_session_count:
                noun = "session" if count == 1 else "sessions"
                print(
                    f"[{utc_now_iso()}] [sessions] {count} runtime {noun} in the "
                    f"registry {registry.path}"
                )
                last_session_count = count

            # Keep the GitHub App token fresh before checking issue closures.
            if token_mgr is not None:
                fresh = token_mgr.current()
                if fresh != token:
                    token = fresh
                    gh.set_token(fresh)
                    print(
                        f"[{utc_now_iso()}] GitHub App token rotated "
                        f"(valid {token_mgr.seconds_remaining() / 60:.0f} more min)"
                    )

            registry.refresh()
            # Retire closed issues before control reconciliation can relaunch a
            # stopped cosolver whose issue was closed while it was held.
            _retire_closed_issues(
                gh, args.repo, state, session_mgr, dry_run=args.dry_run
            )
            save_state(state_path, state)

            resume_eligible = _verified_resume_sessions(
                gh, args.repo, session_mgr, dry_run=args.dry_run
            )
            # --- Out-of-band run control (`sciencehands pause/stop/resume`) ---
            # First thing each cycle, so a hold applied from another terminal
            # takes effect before the daemon starts anything new.
            ctl, replay_triggers = reconcile_run_control(
                repo=args.repo,
                session_mgr=session_mgr,
                runner_script_path=args.runner_script,
                agent_role_config=args.agent_role_config,
                execution_environment=args.execution_environment,
                dry_run=args.dry_run,
                resume_eligible_sessions=resume_eligible,
            )
            held = ctl.is_held()
            _refresh_work_boundary(state, ctl)
            if held:
                queued = control.spool_depth(args.repo)
                print(
                    f"[{utc_now_iso()}] HELD ({ctl.mode.value}) — still polling and "
                    f"queueing to inboxes; starting no sessions"
                    + (f"; {queued} spooled" if queued else "")
                )
            elif ctl.held_issues():
                print(
                    f"[{utc_now_iso()}] issue holds active: "
                    + ", ".join(f"#{n}" for n in ctl.held_issues())
                )

            # Keep the GitHub App token fresh. current() is cached and only calls
            # GitHub when the token is near expiry, so this is ~free per cycle; the
            # manager's on_rotate publishes to env + the agent-mounted token file.
            if token_mgr is not None:
                fresh = token_mgr.current()
                if fresh != token:
                    token = fresh
                    gh.set_token(fresh)
                    print(
                        f"[{utc_now_iso()}] GitHub App token rotated "
                        f"(valid {token_mgr.seconds_remaining() / 60:.0f} more min)"
                    )

            if setup_reminder is not None:
                setup_reminder.maybe_check()

            # Reconcile tmux sessions each cycle; notify the coadvisor about worker agent that crashed
            with control.lifecycle_lock(args.repo):
                registry.refresh()
                crashed_sessions = registry.reconcile_tmux(
                    owner_role=session_mgr.main_role, repo=args.repo
                )
            if crashed_sessions:
                session_mgr.notify_coadvisor_of_crashes(crashed_sessions)

            # Simulated research advisor auto-labeling (opt-in): ensure every open Issue and PR
            # carries args.tag so Alex is looped in automatically, without manual labeling.
            if simulated_research_advisor_auto_label:
                newly_labeled = ensure_advisor_label_on_issues(
                    gh, args.repo, args.tag, state
                )
                if newly_labeled:
                    print(f"[{utc_now_iso()}] advisor: labeled {newly_labeled} Issue(s) "
                          f"'{args.tag}'")
                save_state(state_path, state)

            # Drop posts from people who may not trigger agents, then count each
            # poller's triggers against the rate limit as soon as they arrive: if
            # a later poller raises, the exception handler spools what was
            # collected, and replays are neither checked nor counted again.
            def gated(poll: Callable[[], List[Trigger]]) -> Callable[[], List[Trigger]]:
                return access_gated(
                    poll, access_policy, gh, self_login=self_login, dry_run=args.dry_run,
                )

            rate_limiter.collect(
                triggers,
                [gated(poll) for poll in [
                    lambda: poll_new_issues_created_with_label(
                        gh, args.repo, args.tag, args.mention, state
                    ),
                    lambda: poll_new_prs_created_with_label(
                        gh, args.repo, args.tag, state, mention=args.mention,
                    ),
                    lambda: poll_issue_and_pr_issue_comments(
                        gh, args.repo, args.tag, args.mention, self_login, state
                    ),
                    lambda: poll_pr_review_comments(
                        gh, args.repo, args.tag, args.mention, self_login, state
                    ),
                    lambda: poll_sciencehands_git_tags(gh, args.repo, args.tag, state),
                    lambda: poll_team_discussion_comments(
                        gh, args.repo, self_login, state, mention=args.mention,
                    ),
                ]],
                gh, self_login=self_login, dry_run=args.dry_run,
            )

            # Team-management heartbeat: emit a periodic trigger to the coadvisor
            # when due (cadence is self-paced via schedule_next_heartbeat).
            if team_mgmt_enabled and not held:
                hb_trigger = maybe_build_heartbeat_trigger(
                    state, session_mgr, args.repo, heartbeat_cfg, gh=gh, dry_run=args.dry_run,
                )
                if hb_trigger:
                    print(f"[{utc_now_iso()}] team heartbeat due")
                    triggers.append(hb_trigger)

            triggers = replay_triggers + triggers
            with control.lifecycle_lock(args.repo):
                if control.read_control(args.repo).work_generation != ctl.work_generation:
                    triggers = []
                    polled_work_saved = True
                    raise RuntimeError("Repository reset during polling; discarding pre-reset work")
                if not args.dry_run:
                    control.spool_triggers(
                        args.repo, [trigger_to_dict(trigger) for trigger in triggers],
                        owner_role=session_mgr.main_role.value,
                    )
                    polled_work_saved = True
                save_state(state_path, state)

                if triggers:
                    count = len(triggers)
                    noun = "trigger" if count == 1 else "triggers"
                    print(
                        f"[{utc_now_iso()}] {count} {noun} detected or replayed"
                    )
                    dispatch_triggers(
                        triggers=triggers,
                        session_mgr=session_mgr,
                        runner_script_path=args.runner_script,
                        dry_run=args.dry_run,
                        agent_role_config=args.agent_role_config,
                        execution_environment=args.execution_environment,
                        control_state=ctl,
                    )


            # --- Scan agent outboxes for inter-agent actions ---
            with control.lifecycle_lock(args.repo):
                registry.refresh()
                current_control = control.read_control(args.repo)
                if current_control.work_generation != ctl.work_generation:
                    state = load_state(state_path)
                    _refresh_work_boundary(state, current_control)
                outbox_actions = [] if current_control.is_held() else scan_all_outboxes(
                    session_mgr, repo=args.repo, owner_role=session_mgr.main_role,
                )
                outbox_generation = current_control.work_generation
            if outbox_actions:
                dbg(f"{len(outbox_actions)} outbox action(s) to execute")
                execute_actions(
                    actions=outbox_actions,
                    session_mgr=session_mgr,
                    runner_script_path=args.runner_script,
                    dry_run=args.dry_run,
                    state=state,
                    heartbeat_cfg=heartbeat_cfg,
                    state_path=state_path,
                    work_generation=outbox_generation,
                )
                save_state(state_path, state)

            # Periodic status
            if not args.dry_run:
                from sciencehands.app.recovery_notifications import notify_pending

                for recovery_session in registry.sessions.values():
                    if (
                        recovery_session.role is AgentRole.COADVISOR
                        and recovery_session.repo == args.repo
                        and recovery_session.workspace_dir
                    ):
                        notify_pending(Path(recovery_session.workspace_dir), gh, self_login)

            if DEBUG:
                dbg(session_mgr.get_session_status_report())

            # Cross-session token usage table.
            if (
                time.time() - last_agg_token_log_ts
                >= AGGREGATED_TOKEN_USAGE_LOG_INTERVAL_S
            ):
                _log_aggregated_token_usage(session_mgr)
                last_agg_token_log_ts = time.time()

            # Refresh transcripts on a timer, not per cycle. A long-running agent
            # sends no messages for hours, so a transcript that only updated on an
            # outbox action would show stale steps for the whole task — the case
            # issue #84 is about. Held repos are skipped: nothing is progressing.
            if (
                transcripts_enabled
                and not held
                and time.time() - last_transcript_ts >= transcript.REFRESH_INTERVAL_S
            ):
                updated = transcript.refresh_all(session_mgr)
                if updated:
                    dbg(f"refreshed {updated} transcript(s)")
                last_transcript_ts = time.time()

        except Exception as e:
            print(f"[error] {e!r}")
            state = load_state(state_path)
            state.update(repo=args.repo, daemon_role=args.agent_role)
            if not args.dry_run and not polled_work_saved:
                with control.lifecycle_lock(args.repo):
                    if control.read_control(args.repo).work_generation == ctl.work_generation:
                        control.spool_triggers(
                            args.repo, [trigger_to_dict(trigger) for trigger in triggers],
                            owner_role=session_mgr.main_role.value,
                        )

        # Sliced sleep: a control change wakes the daemon in ~1s instead of
        # waiting out the full poll interval.
        _sleep_watching_control(args.repo, args.interval, ctl)


if __name__ == "__main__":
    raise SystemExit(main())
