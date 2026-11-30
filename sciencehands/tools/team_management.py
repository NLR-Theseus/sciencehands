"""Team-management tool handlers for the ScienceHands coadvisor.

Mirrors the design of ``sciencehands/tools/communication.py``: each public
function is a handler dispatched via ``sciencehands.handlers.call`` from a
matching ``@mcp.tool`` in ``thes_mcp/coadvisor/delegation_mcp_server.py``. The
tool docstrings (visible in the coadvisor's system prompt) describe behavior;
this module holds the mechanics, keeping bash/GraphQL/git out of the prompt.

Two tools:
  * ``post_team_discussion_comment`` — reply on the pinned "Team Roster and
    Discussion" thread (GitHub Discussions GraphQL; the REST issue-comment
    endpoint 404s for discussions).
  * ``submit_team_roster_and_plan_update`` — validate a new ``team.json`` and open a PR
    with it (never committed straight to the default branch).

These run inside the coadvisor container, where the repo is cloned at
``/workspace/project/<repo>``.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

from sciencehands.common import tool_fail_return
from sciencehands.github import load_github_token
from sciencehands.github_host import gh_cli_env, graphql_url, parse_repo_url

_PROJECT_DIR = Path("/workspace/project")
_DISCUSSION_TITLE = "Team Roster and Discussion"
_HEARTBEAT_ANCHOR_MARKER = "<!-- sciencehands:heartbeat-anchor -->"
_HEARTBEAT_ANCHOR_BODY = (
    "Co-Advisor heartbeat updates\n\n"
    "Periodic heartbeat updates are posted as replies to this comment.\n\n"
    f"{_HEARTBEAT_ANCHOR_MARKER}"
)

# Required top-level fields on every team.json member (see SKILL/schema docs).
_REQUIRED_FIELDS = ["id", "personType"]

# `id` doubles as a path key: it names the member's memory directory
# (`.sciencehands/<id>/`) and is the target of `advisorIds`. So it must be a
# stable, filesystem/URL-safe name
_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


# ---------------------------------------------------------------------------
# Repo / GitHub helpers
# ---------------------------------------------------------------------------
def _repo_dir() -> Optional[Path]:
    """Locate the cloned repo (``/workspace/project/<repo>``)."""
    override = os.getenv("SCIENCEHANDS_REPO_DIR")
    if override and (Path(override) / ".git").exists():
        return Path(override)
    if _PROJECT_DIR.exists():
        candidates = [p for p in _PROJECT_DIR.iterdir() if (p / ".git").exists()]
        if candidates:
            return candidates[0]
    return None


def _repo_slug(repo_dir: Path) -> Optional[Tuple[str, str]]:
    """(owner, repo) parsed from the origin remote, token/`.git` stripped."""
    out = subprocess.run(
        ["git", "-C", str(repo_dir), "remote", "get-url", "origin"],
        capture_output=True,
        text=True,
    )
    parsed = parse_repo_url(out.stdout.strip())
    if not parsed:
        return None
    owner, name = parsed[1].split("/", 1)
    return owner, name


def _default_branch(repo_dir: Path) -> str:
    out = subprocess.run(
        [
            "git",
            "-C",
            str(repo_dir),
            "symbolic-ref",
            "--short",
            "refs/remotes/origin/HEAD",
        ],
        capture_output=True,
        text=True,
    )
    return out.stdout.strip().removeprefix("origin/") or "main"


def _graphql(query: str, variables: Dict[str, Any], token: str) -> Dict[str, Any]:
    r = requests.post(
        graphql_url(),
        json={"query": query, "variables": variables},
        headers={
            "Authorization": f"bearer {token}",
            "User-Agent": "sciencehands-team-management",
        },
        timeout=30,
    )
    data = r.json()
    if r.status_code != 200 or "errors" in data:
        raise RuntimeError(data.get("errors") or f"HTTP {r.status_code}: {r.text}")
    return data["data"]


def _resolve_discussion_id(
    repo_dir: Path, owner: str, repo: str, token: str
) -> Optional[str]:
    """Node id of the pinned team discussion, from cache or a GraphQL lookup."""
    cache = repo_dir / ".github" / "team-discussion.json"
    if cache.exists():
        try:
            cached = json.loads(cache.read_text())
            if cached.get("id"):
                return cached["id"]
        except Exception:
            pass
    data = _graphql(
        """
        query($owner:String!,$repo:String!){
          repository(owner:$owner,name:$repo){
            discussions(first:50,orderBy:{field:UPDATED_AT,direction:DESC}){
              nodes{ id number title }
            }
          }
        }""",
        {"owner": owner, "repo": repo},
        token,
    )
    nodes = (data.get("repository") or {}).get("discussions", {}).get("nodes", [])
    for node in nodes:
        if node.get("title") == _DISCUSSION_TITLE:
            return node.get("id")
    return None


def _resolve_heartbeat_anchor_id(discussion_id: str, token: str) -> Optional[str]:
    """Find the stable top-level comment used to thread heartbeat updates."""
    cursor = None
    while True:
        data = _graphql(
            """
            query($id:ID!,$after:String){
              node(id:$id){
                ... on Discussion {
                  comments(first:100,after:$after){
                    nodes{id body}
                    pageInfo{hasNextPage endCursor}
                  }
                }
              }
            }""",
            {"id": discussion_id, "after": cursor},
            token,
        )
        comments = (
            (data.get("node") or {}).get("comments")
            or {"nodes": [], "pageInfo": {"hasNextPage": False}}
        )
        for comment in comments.get("nodes") or []:
            if _HEARTBEAT_ANCHOR_MARKER in (comment.get("body") or ""):
                return comment.get("id")
        page_info = comments.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            return None
        cursor = page_info.get("endCursor")
        if not cursor:
            raise RuntimeError("Heartbeat anchor pagination returned no end cursor")


# ---------------------------------------------------------------------------
# team.json validation
# ---------------------------------------------------------------------------
def _validate_team(people: Any) -> List[str]:
    """Return a list of human-readable validation errors (empty == valid)."""
    if not isinstance(people, list) or not people:
        return ["team.json must be a non-empty JSON array of member objects."]

    errors: List[str] = []
    ids: set = set()
    for i, p in enumerate(people):
        if not isinstance(p, dict):
            errors.append(f"entry {i} is not a JSON object.")
            continue
        who = p.get("id", f"#{i}")
        for field in _REQUIRED_FIELDS:
            if field not in p:
                errors.append(f"entry {who}: missing required field '{field}'.")
        if "advisorIds" not in p and "advisorId" not in p:
            errors.append(f"entry {who}: missing required field 'advisorIds'.")
        elif "advisorIds" in p and not isinstance(p.get("advisorIds"), list):
            errors.append(f"entry {who}: advisorIds must be a list of member ids.")
        pid = p.get("id")
        if pid in ids:
            errors.append(f"duplicate id '{pid}'.")
        if pid is not None:
            ids.add(pid)
            if not _ID_RE.match(str(pid)):
                errors.append(
                    f"entry {who}: id '{pid}' must be a path-safe named handle "
                    f"matching {_ID_RE.pattern} (no spaces/slashes/dots) — it is "
                    f"used as the member's memory directory and advisorIds target."
                )
        person_type = p.get("personType")
        if person_type not in ("Human", "AI"):
            errors.append(
                f"entry {who}: personType must be 'Human' or 'AI', "
                f"got {person_type!r}."
            )

        # `identity_class` is the capability template an AI Identity is built
        # from (e.g. `literature_review`). Required for recruited AI Identities;
        # the coadvisor has none. Validate the charset whenever present.
        identity_class = p.get("identity_class")
        if identity_class is not None and not _ID_RE.match(str(identity_class)):
            errors.append(
                f"entry {who}: identity_class '{identity_class}' must match "
                f"{_ID_RE.pattern}."
            )

        reputation = (p.get("metadata") or {}).get("reputation")
        if reputation is not None and not isinstance(reputation, dict):
            errors.append(
                f"entry {who}: metadata.reputation must be an object "
                f"(e.g. {{merged_prs, avg_feedback_rounds, first_seen}})."
            )
        issues = (p.get("plan") or {}).get("githubIssues", "") or ""
        if issues and not re.fullmatch(r"\s*#\d+(\s*,\s*#\d+)*\s*", issues):
            errors.append(
                f"entry {who}: plan.githubIssues must be comma-separated #NNN "
                f"tokens, got {issues!r}."
            )

    by_id = {p.get("id"): p for p in people if isinstance(p, dict)}
    coadvisor_ids = {
        p.get("id")
        for p in people
        if isinstance(p, dict)
        and p.get("personType") == "AI"
        and not p.get("identity_class")
    }
    # An Identity row that forgets `identity_class` is indistinguishable from the
    # coadvisor, so it escapes the advisor checks below and charts with no edges.
    if len(coadvisor_ids) > 1:
        errors.append(
            "team.json must contain exactly one Co-Advisor (an AI row without "
            f"'identity_class'); found {sorted(str(i) for i in coadvisor_ids)}. "
            "Recruited AI Identities need an 'identity_class'."
        )
    for p in people:
        if not isinstance(p, dict):
            continue
        advisors = _advisor_ids(p)
        for advisor_id in advisors:
            if advisor_id not in ids:
                errors.append(
                    f"entry {p.get('id', '?')}: advisorIds entry '{advisor_id}' "
                    "does not resolve to a known id."
                )
        advisor_is_ai = any(
            by_id.get(advisor_id, {}).get("personType") == "AI"
            for advisor_id in advisors
        )
        if (
            p.get("personType") == "AI"
            and p.get("identity_class")
            and not (set(advisors) & coadvisor_ids)
        ):
            errors.append(
                f"entry {p.get('id', '?')}: recruited AI Identity must include "
                "the Co-Advisor in advisorIds."
            )
        if p.get("personType") == "AI" and advisor_is_ai and not p.get("identity_class"):
            # An AI advisor relationship without an identity class is reserved
            # for the coadvisor itself.
            errors.append(
                f"entry {p.get('id', '?')}: AI Identity is missing 'identity_class' "
                "(the capability template it is instantiated from)."
            )

    # advisor cycles: shared advisors are valid; only a node repeated on the
    # current path is a cycle.
    def visit(current: str, path: set[str], origin: str) -> None:
        if current in path:
            errors.append(f"advisor cycle involving id '{origin}'.")
            return
        next_path = path | {current}
        for advisor_id in _advisor_ids(by_id.get(current, {})):
            if advisor_id in by_id:
                visit(advisor_id, next_path, origin)

    for p in people:
        if isinstance(p, dict) and p.get("id"):
            visit(p["id"], set(), p["id"])

    # de-dup while preserving order
    seen_msgs: set = set()
    return [e for e in errors if not (e in seen_msgs or seen_msgs.add(e))]


def _advisor_ids(person: Dict[str, Any]) -> List[str]:
    """Return canonical advisor ids, accepting the legacy singular field."""
    values = person.get("advisorIds")
    if values is None:
        legacy = person.get("advisorId", "")
        return [legacy] if legacy else []
    if not isinstance(values, list):
        return []
    result = [value for value in values if isinstance(value, str) and value]
    legacy = person.get("advisorId", "")
    if legacy and legacy not in result:
        result.append(legacy)
    return result


# ---------------------------------------------------------------------------
# Tool handlers
# ---------------------------------------------------------------------------
def post_team_discussion_comment(args: Dict[str, Any]) -> Dict[str, Any]:
    token = load_github_token()
    if not token:
        return tool_fail_return(
            step="post_team_discussion_comment",
            msg="GitHub token not available in the coadvisor MCP server process.",
            suggestion="Verify the agent GH token.",
            debug_info={},
        )
    body = args.get("body")
    reply_to = args.get("reply_to_comment_id")
    heartbeat_update = args.get("heartbeat_update") is True
    if not body:
        return tool_fail_return(
            step="post_team_discussion_comment",
            msg="Missing required field: body",
            suggestion="Provide the comment body to post on the discussion.",
            debug_info={"args": args},
        )

    repo_dir = _repo_dir()
    if not repo_dir:
        return tool_fail_return(
            step="post_team_discussion_comment",
            msg="Could not locate the cloned repo under /workspace/project.",
            suggestion="Ensure the repository was cloned into the workspace.",
            debug_info={},
        )
    slug = _repo_slug(repo_dir)
    if not slug:
        return tool_fail_return(
            step="post_team_discussion_comment",
            msg="Could not determine owner/repo from the git origin remote.",
            suggestion="Ensure 'origin' points at a GitHub repo.",
            debug_info={},
        )
    owner, repo = slug
    try:
        discussion_id = _resolve_discussion_id(repo_dir, owner, repo, token)
    except Exception as e:
        return tool_fail_return(
            step="post_team_discussion_comment",
            msg=f"Failed to resolve the pinned discussion: {e}",
            suggestion="Retry, or check that Discussions are enabled on the repo.",
            debug_info={},
        )
    if not discussion_id:
        return tool_fail_return(
            step="post_team_discussion_comment",
            msg=f"Pinned '{_DISCUSSION_TITLE}' discussion not found.",
            suggestion=(
                "The render workflow may not have created it yet — tell the user "
                "it will appear after the next workflow run."
            ),
            debug_info={},
        )

    if heartbeat_update:
        try:
            reply_to = _resolve_heartbeat_anchor_id(discussion_id, token)
            if not reply_to:
                anchor_data = _graphql(
                    """
                    mutation($id:ID!,$body:String!){
                      addDiscussionComment(input:{discussionId:$id,body:$body}){
                        comment{id}
                      }
                    }""",
                    {"id": discussion_id, "body": _HEARTBEAT_ANCHOR_BODY},
                    token,
                )
                reply_to = (
                    anchor_data.get("addDiscussionComment", {})
                    .get("comment", {})
                    .get("id")
                )
                if not reply_to:
                    raise RuntimeError("GitHub did not return the heartbeat anchor id")
        except Exception as e:
            return tool_fail_return(
                step="post_team_discussion_comment",
                msg=f"Failed to resolve or create the heartbeat anchor: {e}",
                suggestion="Verify the token has Discussions: write permission.",
                debug_info={},
            )

    # Sign and add cost footer (mirrors post_issue_PR_comment).
    from sciencehands.tools.communication import _get_call_cost_footer

    _ROLE_DISPLAY = {
        "coadvisor": "ScienceHands Coadvisor",
        "simulated_research_advisor": "Alex",
    }
    identity = os.environ.get("SCIENCEHANDS_IDENTITY", "").strip()
    if not identity:
        role = os.environ.get("SCIENCEHANDS_AGENT_ROLE", "").strip()
        identity = _ROLE_DISPLAY.get(role, "")
    if identity and identity not in body:
        body += f"\n\n— *{identity}*"
    body += _get_call_cost_footer()

    variables: Dict[str, Any] = {"id": discussion_id, "body": body}
    if reply_to:
        variables["parent"] = reply_to
        mutation = """
        mutation($id:ID!,$body:String!,$parent:ID!){
          addDiscussionComment(input:{discussionId:$id,body:$body,replyToId:$parent}){
            comment{ id url }
          }
        }"""
    else:
        mutation = """
        mutation($id:ID!,$body:String!){
          addDiscussionComment(input:{discussionId:$id,body:$body}){
            comment{ id url }
          }
        }"""
    try:
        data = _graphql(mutation, variables, token)
        url = data["addDiscussionComment"]["comment"]["url"]
    except Exception as e:
        return tool_fail_return(
            step="post_team_discussion_comment",
            msg=f"Failed to post the discussion comment: {e}",
            suggestion="Verify the token has Discussions: write permission.",
            debug_info={},
        )
    return {
        "success": True,
        "blocked": False,
        "message": f"Posted comment to the team discussion: {url}",
    }


def submit_team_roster_and_plan_update(args: Dict[str, Any]) -> Dict[str, Any]:
    token = load_github_token()
    if not token:
        return tool_fail_return(
            step="submit_team_roster_and_plan_update",
            msg="GitHub token not available in the coadvisor MCP server process.",
            suggestion="Verify the agent GH token.",
            debug_info={},
        )
    raw = args.get("team_json")
    summary = args.get("change_summary")
    team_plan_md = args.get("team_plan_md")
    base_commit = args.get("base_commit")

    if not isinstance(base_commit, str) or not re.fullmatch(
        r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", base_commit
    ):
        return tool_fail_return(
            step="submit_team_roster_and_plan_update",
            msg="base_commit must be the full Git commit SHA read before preparing this update.",
            suggestion=(
                "Refresh from the remote default branch safely, run git rev-parse HEAD, "
                "then reread team.json and team_plan.md and reconcile before resubmitting. "
                "Do not replace only the SHA on an already prepared update."
            ),
            debug_info={},
        )

    if raw is None or not summary or not team_plan_md:
        return tool_fail_return(
            step="submit_team_roster_and_plan_update",
            msg="Missing required fields: team_json, team_plan_md, and change_summary",
            suggestion="Pass the full updated team.json, team_plan.md, and a one-line summary.",
            debug_info={"args": args},
        )

    if isinstance(raw, str):
        try:
            people = json.loads(raw)
        except Exception as e:
            return tool_fail_return(
                step="submit_team_roster_and_plan_update",
                msg=f"team_json is not valid JSON: {e}",
                suggestion="Pass the full team.json as a JSON array (string).",
                debug_info={},
            )
    else:
        people = raw

    errors = _validate_team(people)
    if errors:
        return tool_fail_return(
            step="submit_team_roster_and_plan_update",
            msg="team.json failed validation:\n- " + "\n- ".join(errors),
            suggestion="Fix the listed problems and resubmit.",
            debug_info={"errors": errors},
        )
    
    repo_dir = _repo_dir()
    if not repo_dir:
        return tool_fail_return(
            step="submit_team_roster_and_plan_update",
            msg="Could not locate the cloned repo under /workspace/project.",
            suggestion="Ensure the repository was cloned into the workspace.",
            debug_info={},
        )
    slug = _repo_slug(repo_dir)
    owner, repo = slug if slug else ("", "")
    default = _default_branch(repo_dir)
    branch = f"team/roster-update-{int(time.time())}"
    content = json.dumps(people, indent=2) + "\n"
    env = {**os.environ, **gh_cli_env(token)}

    try:
        subprocess.run(
            ["git", "-C", str(repo_dir), "fetch", "origin", default, "--quiet"],
            env=env, capture_output=True, text=True, check=True,
        )
        remote_commit = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "--verify", "FETCH_HEAD^{commit}"],
            env=env, capture_output=True, text=True, check=True,
        ).stdout.strip()
        subprocess.run(
            ["git", "-C", str(repo_dir), "merge-base", "--is-ancestor",
             base_commit, remote_commit],
            env=env, capture_output=True, text=True, check=True,
        )
        changed = subprocess.run(
            ["git", "-C", str(repo_dir), "diff", "--name-only",
             base_commit, remote_commit, "--", "team.json", "team_plan.md"],
            env=env, capture_output=True, text=True, check=True,
        ).stdout.strip()
    except subprocess.CalledProcessError as error:
        return tool_fail_return(
            step="submit_team_roster_and_plan_update",
            msg=(
                f"Could not fetch/verify the team update base: "
                f"{error.stderr.strip() or str(error)}"
            ),
            suggestion=(
                "Resolve the fetch or base revision error, safely refresh the default "
                "branch, and reread both team files before preparing a new submission."
            ),
            debug_info={},
        )
    if changed:
        return tool_fail_return(
            step="submit_team_roster_and_plan_update",
            msg=f"Remote team state changed since base_commit: {changed}",
            suggestion=(
                "Safely refresh from the remote default branch, run git rev-parse HEAD, "
                "and reread team.json and team_plan.md. Reconcile your intended edits "
                "against those contents and resubmit with that base_commit. "
                "Do not reuse the stale payload with a new SHA."
            ),
            debug_info={"base_commit": base_commit, "remote_commit": remote_commit},
        )

    # Work in an isolated git worktree so the coadvisor's own checkout (which the
    # agent may be using via the terminal tool) is never switched out from under it.
    tmp = tempfile.mkdtemp(prefix="sh-team-roster-")
    worktree = os.path.join(tmp, "wt")
    try:
        add = subprocess.run(
            [
                "git",
                "-C",
                str(repo_dir),
                "worktree",
                "add",
                "-b",
                branch,
                worktree,
                remote_commit,
            ],
            env=env,
            capture_output=True,
            text=True,
        )
        if add.returncode != 0:
            return tool_fail_return(
                step="submit_team_roster_and_plan_update",
                msg=f"Could not create an isolated work area: {add.stderr.strip()}",
                suggestion="Retry; if it persists the repo state may need attention.",
                debug_info={},
            )

        Path(worktree, "team.json").write_text(content)
        subprocess.run(
            ["git", "-C", worktree, "add", "team.json"],
            env=env,
            capture_output=True,
            text=True,
        )
        Path(worktree, "team_plan.md").write_text(team_plan_md)
        subprocess.run(
            ["git", "-C", worktree, "add", "team_plan.md"],
            env=env,
            capture_output=True,
            text=True,
        )

        commit = subprocess.run(
            [
                "git",
                "-C",
                worktree,
                "-c",
                "user.name=ScienceHands Coadvisor",
                "-c",
                "user.email=sciencehands@noreply.github.com",
                "commit",
                "-m",
                f"team: {summary}",
            ],
            env=env,
            capture_output=True,
            text=True,
        )
        if commit.returncode != 0:
            blob = commit.stdout + commit.stderr
            if "nothing to commit" in blob:
                return tool_fail_return(
                    step="submit_team_roster_and_plan_update",
                    msg="No changes versus the current roster and plan on the default branch.",
                    suggestion="team.json and team_plan.md already match; nothing to submit.",
                    debug_info={},
                )
            return tool_fail_return(
                step="submit_team_roster_and_plan_update",
                msg=f"git commit failed: {blob.strip()}",
                suggestion="Retry.",
                debug_info={},
            )

        push = subprocess.run(
            ["git", "-C", worktree, "push", "-u", "origin", branch],
            env=env,
            capture_output=True,
            text=True,
        )
        if push.returncode != 0:
            return tool_fail_return(
                step="submit_team_roster_and_plan_update",
                msg=f"git push failed: {push.stderr.strip()}",
                suggestion="The token may lack write access to the repo.",
                debug_info={},
            )

        pr = subprocess.run(
            [
                "gh",
                "pr",
                "create",
                "--base",
                default,
                "--head",
                branch,
                "--title",
                f"team: {summary}",
                "--body",
                (
                    "Automated team-roster and plan update by the ScienceHands coadvisor.\n\n"
                    f"{summary}\n\n"
                    "Review and merge to update `TEAM.md` and the pinned "
                    '"Team Roster and Discussion" thread.'
                ),
            ],
            cwd=worktree,
            env=env,
            capture_output=True,
            text=True,
        )
        pr_url = (pr.stdout or "").strip()
        if pr.returncode != 0 or not pr_url.startswith("http"):
            return {
                "success": True,
                "blocked": False,
                "message": (
                    f"Pushed branch {branch}, but `gh pr create` failed "
                    f"({pr.stderr.strip()}). Open the PR manually against {default}."
                ),
            }
        # Supersede any OTHER open roster-update PRs: this new PR consolidates the
        # roster, so earlier open `team/roster-update-*` PRs are redundant. Comment on
        # each so it's clear it's no longer needed, then best-effort close it (never
        # fail this update if closing is not permitted — the comment still stands).
        superseded: List[int] = []
        try:
            new_num = pr_url.rstrip("/").split("/")[-1]
            listing = subprocess.run(
                ["gh", "pr", "list", "--state", "open",
                 "--json", "number,headRefName", "--limit", "100"],
                cwd=worktree, env=env, capture_output=True, text=True,
            )
            if listing.returncode == 0:
                for p in json.loads(listing.stdout or "[]"):
                    head = (p.get("headRefName") or "")
                    num = p.get("number")
                    if num is None or head == branch:
                        continue
                    if not head.startswith("team/roster-update-"):
                        continue
                    subprocess.run(
                        ["gh", "pr", "comment", str(num), "--body",
                         f"Superseded by #{new_num}, which consolidates these roster "
                         "changes into one batch. This PR is no longer needed; closing it."],
                        cwd=worktree, env=env, capture_output=True, text=True,
                    )
                    subprocess.run(
                        ["gh", "pr", "close", str(num)],
                        cwd=worktree, env=env, capture_output=True, text=True,
                    )
                    superseded.append(num)
        except Exception:
            pass  # best-effort cleanup; never block the roster update on it

        msg = f"Opened a team-roster and plan update PR for review: {pr_url}"
        if superseded:
            joined = ", ".join(f"#{n}" for n in superseded)
            msg += f" (superseded prior roster PR(s) {joined}: commented and closed)"
        return {"success": True, "blocked": False, "message": msg}
    finally:
        subprocess.run(
            ["git", "-C", str(repo_dir), "worktree", "remove", "--force", worktree],
            env=env,
            capture_output=True,
            text=True,
        )
        shutil.rmtree(tmp, ignore_errors=True)


def list_available_roles(args: Dict[str, Any]) -> Dict[str, Any]:
    """List the AI Identities already on the team plus the recruitable capability
    templates, so the coadvisor can pick an existing team member to delegate to
    or recruit a new one that matches a task.

    - Recruitable Identity Classes are the YAML files under
      ``sciencehands/agents/config/cosolver/`` that declare an ``identity_class``
      key (role configs like ``default.yaml``/``cfd.yaml`` declare ``role``
      instead, so they're excluded regardless of filename).
    - Recruited Identities are the ``personType: AI`` rows in ``team.json`` that
      carry an ``identity_class`` (with their reputation and active Issues).
    Never raises: a missing config/roster just yields an empty list.
    """
    templates: List[Dict[str, Any]] = []
    debug = {}
    try:
        from importlib.resources import files

        from sciencehands.common import load_yaml
        cfg_dir = Path(str(files("sciencehands"))) / "agents" / "config" / "cosolver"
        # first try to locate from the developer overlay
        developer_overlay = os.getenv("CONTAINER_DEVELOPER_OVERLAY_ROOT", None)
        debug["developer_overlay"] = developer_overlay
        if developer_overlay:
            overlay_path = Path(developer_overlay) / "agents" / "config" / "cosolver"
            if overlay_path.exists():
                cfg_dir = overlay_path
        debug["cfg_dir"] = str(cfg_dir)
        for path in sorted(cfg_dir.glob("*.yaml")):
            data = load_yaml(path) or {}
            ic = data.get("identity_class")
            if not ic:
                continue  # a role config (e.g. default.yaml, cfd.yaml), not an Identity Class
            templates.append(
                {
                    "identity_class": ic,
                    "description": " ".join((data.get("description") or "").split()),
                    "consult_on": data.get("consult_on", ""),
                    "known_limitations": data.get("known_limitations", ""),
                }
            )
    except Exception as e:  # noqa: BLE001 - best-effort catalog
        print(f"[list_available_roles] could not read Identity Classes: {e}")
        debug["error"] = str(e)

    #  surface the default (identity-less) cosolver as an option for general-purpose delegation when no specialist class fits
    templates.append(
        {
            "identity_class": None,
            "description": (
                "Default general-purpose cosolver (no specialization). Can plan, write "
                "and run code, edit files, and coordinate sub-agents. Use it by "
                "delegating WITHOUT an identity/identity_class when no specialist "
                "Identity Class fits the task."
            ),
            "consult_on": (
                "general research and engineering, including code execution and data "
                "work, when no specialist class fits"
            ),
            "known_limitations": "",
        }
    )

    identities: List[Dict[str, Any]] = []
    repo_dir = _repo_dir()
    team_path = (repo_dir / "team.json") if repo_dir else None
    if team_path and team_path.exists():
        try:
            people = json.loads(team_path.read_text())
            for p in people if isinstance(people, list) else []:
                if not isinstance(p, dict):
                    continue
                if p.get("personType") == "AI" and p.get("identity_class"):
                    meta = p.get("metadata") or {}
                    identities.append(
                        {
                            "id": p.get("id"),
                            "identity_class": p.get("identity_class"),
                            "consultOn": meta.get("consultOn", ""),
                            "known_limitations": meta.get("known_limitations", ""),
                            "reputation": meta.get("reputation", {}),
                            "activeIssues": (p.get("plan") or {}).get("githubIssues", ""),
                        }
                    )
        except Exception as e:  # noqa: BLE001 - best-effort catalog
            print(f"[list_available_roles] could not read team.json: {e}")

    return {
        "success": True,
        "blocked": False,
        "message": (
            f"{len(identities)} AI Identity(ies) on the team; "
            f"{len(templates)} recruitable Identity Class(es)."
        ),
        "recruited_identities": identities,
        "recruitable_identity_classes": templates,
        "debug": debug,
    }
