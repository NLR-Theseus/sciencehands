import json
import os
import re
import time
import uuid
import urllib.request
from pathlib import Path
from sciencehands.common import tool_fail_return
from sciencehands.app import file_state
from sciencehands.github import (
    load_github_token,
    gh,
    parse_issue_parts
)
from sciencehands.github import (
    post_comment,
    load_github_token,
)

_AGENT_SERVER_URL = "http://localhost:8000"
_CONVERSATION_ID_PATH = Path("/workspace/conversation_id.txt")
_AGENT_MODEL_PATH = Path("/workspace/agent_model.txt")


def _get_outbox_path() -> Path:
    """Return the outbox directory path.

    Reads ``SCIENCEHANDS_OUTBOX_DIR`` from the environment so the path can be
    overridden when running outside a Docker workspace (e.g. GitHub Actions CI).
    Falls back to the Docker-standard ``/workspace/outbox``.
    """
    override = os.environ.get("SCIENCEHANDS_OUTBOX_DIR", "").strip()
    return Path(override) if override else Path("/workspace/outbox")


def _write_action(outbox: Path, payload: dict) -> None:
    if not outbox.is_dir():
        raise RuntimeError(f"Outbox directory does not exist: {outbox}")
    payload["timestamp"] = time.time()
    path = outbox / f"action_{int(payload['timestamp'] * 1000)}_{uuid.uuid4().hex}.json"
    file_state.atomic_write(path, payload, mode=0o644)

# Fallback pricing ($/token) — used when the API returns cost=0.
# Keys are substrings of the lowercased model name; longest match wins.
_FALLBACK_COST_PER_TOKEN: dict[str, dict[str, float]] = {
    "claude-sonnet-4-6": {
        "input": 3.0e-6,
        "output": 15.0e-6,
        "cache_read": 0.30e-6,
        "cache_write": 3.75e-6,
    },
    "claude-sonnet-4-5": {
        "input": 3.0e-6,
        "output": 15.0e-6,
        "cache_read": 0.30e-6,
        "cache_write": 3.75e-6,
    },
    "claude-haiku-4-5": {
        "input": 1.0e-6,
        "output": 5.0e-6,
        "cache_read": 0.10e-6,
        "cache_write": 1.25e-6,
    },
    "gpt-5-mini": {
        "input": 0.25e-6,
        "output": 2.00e-6,
        "cache_read": 0.025e-6,
        "cache_write": 0.0,
    },
    "gpt-5": {
        "input": 2.5e-6,
        "output": 15.0e-6,
        "cache_read": 0.50e-6,
        "cache_write": 0.0,
    },
}


def _fallback_cost(
    model_name: str, prompt: int, completion: int, cache_read: int, cache_write: int
) -> float:
    name = model_name.lower()
    for key in sorted(_FALLBACK_COST_PER_TOKEN, key=len, reverse=True):
        if key in name:
            p = _FALLBACK_COST_PER_TOKEN[key]
            return (
                prompt * p["input"]
                + completion * p["output"]
                + cache_read * p["cache_read"]
                + cache_write * p["cache_write"]
            )
    return 0.0


def _get_call_cost_footer() -> str:
    """Return a markdown cost footer by querying the local agent server for
    real-time stats.
    """
    try:
        if not _CONVERSATION_ID_PATH.exists():
            return ""
        conv_id = _CONVERSATION_ID_PATH.read_text().strip()
        if not conv_id:
            return ""

        url = f"{_AGENT_SERVER_URL}/api/conversations/{conv_id}"
        with urllib.request.urlopen(url, timeout=3) as resp:
            info = json.loads(resp.read())

        stats = info.get("stats") or {}
        usage_map = stats.get("usage_to_metrics") or {}

        total_prompt = total_completion = total_cache_read = total_cache_write = 0
        total_cost = 0.0
        for metrics in usage_map.values():
            tu = metrics.get("accumulated_token_usage") or {}
            total_prompt += tu.get("prompt_tokens", 0)
            total_completion += tu.get("completion_tokens", 0)
            total_cache_read += tu.get("cache_read_tokens", 0)
            total_cache_write += tu.get("cache_write_tokens", 0)
            total_cost += metrics.get("accumulated_cost", 0.0) or 0.0

        # Apply fallback pricing when cost is 0 but tokens are non-zero
        if total_cost == 0.0 and (total_prompt + total_completion) > 0:
            model_name = ""
            if _AGENT_MODEL_PATH.exists():
                model_name = _AGENT_MODEL_PATH.read_text().strip()
            total_cost = _fallback_cost(
                model_name,
                total_prompt,
                total_completion,
                total_cache_read,
                total_cache_write,
            )

        if total_cost <= 0:
            return ""

        return (
            f"\n\n---\n"
            f"💰 **Token usage (Conversation {conv_id[:6]}...):** "
            f"prompt={total_prompt:,} · completion={total_completion:,} · "
            f"cache_read={total_cache_read:,} · **cost=${total_cost:.4f}**"
        )
    except Exception:
        return ""





def async_delegate_tool(args):
    """
    Args:
        args: dict containing
            - task_description: str, required, description of the research task to delegate.
            - repo: str, required, the GitHub repository in owner/repo format.
            - issue_url: str, optional, existing GitHub issue URL to associate with the task.
                    if one doesn't exist, a new issue will be created.
            - identity: str, optional, the team Identity (Role) to delegate to — the
                    team.json id of a persistent AI team member (e.g.
                    "OrganicChemistryLiteratureAgent"). None = a generic one-off cosolver
                    that does not appear on the team roster.
            - identity_class: str, optional, the Identity's capability template (e.g.
                    "literature_agent") the cosolver is built from (its specialization
                    prompt/skills). Pass alongside `identity`.
            - assignee: str, optional, GitHub login of the human owner to assign to the
                    tracking Issue (a leading "@" is stripped). Best-effort — a failed
                    assignment is logged and does not block delegation.
    Returns:
        dict with keys:
            - success: bool, True if the action was successfully written to outbox.
            - blocked: bool, True if the action is blocked and requires user input.
            - message: str, optional, message indicating the result of the action.
    """
    task_description = args.get("task_description")
    issue_url = args.get("issue_url")
    # The team Identity (Role) to delegate to, e.g. "OrganicChemistryLiteratureAgent".
    # None means a generic cosolver that does not appear on the team roster.
    identity = args.get("identity") or None
    # The Identity's capability template (e.g. "literature_agent") — selects the
    # specialization prompt/skills the cosolver is built from.
    identity_class = args.get("identity_class") or None
    # GitHub login of the human owner to assign to the tracking Issue (accountability).
    assignee = (args.get("assignee") or "").lstrip("@").strip() or None
    if not task_description:
        return tool_fail_return(
            step="async_delegate_tool",
            msg="Missing required field: task_description",
            suggestion="Task description associated with the task is required.",
            debug_info={"args": args},
        )
    # Validate identity / identity_class at the source: both are used unquoted as
    # directory names (`.sciencehands/<identity>/`) and in shell env exports, must be path-safe
    for _label, _val in (("identity", identity), ("identity_class", identity_class)):
        if _val is not None and not re.fullmatch(r"[A-Za-z0-9_-]+", _val):
            return tool_fail_return(
                step="async_delegate_tool",
                msg=f"{_label} '{_val}' is not a path-safe handle.",
                suggestion=(
                    f"{_label} must match ^[A-Za-z0-9_-]+$ (letters, digits, '-', '_'; "
                    "no spaces, slashes, or dots) — it names a directory and a shell env "
                    "var. Use e.g. 'FishSpeciationLiteratureAgent'."
                ),
                debug_info={"args": args},
            )
    if not issue_url:
        repo = args.get("repo")
        if not repo:
            return tool_fail_return(
                step="async_delegate_tool",
                msg="Missing required field: repo",
                suggestion="GitHub repository associated with the task is required when no Issue is provided.",
                debug_info={"args": args},
            )

        # create new github issue for the research task
        title = f"{task_description[:50]}..."
        body = f"{task_description}\n\n--Automated issue created by the ScienceHands Co-Advisor."
        cmd = ["issue", "create", "--title", title, "--body", body, "--repo", repo]

        out = gh(cmd, timeout=60)
        if out.returncode != 0:
            err = out.stderr or "gh failed"
            return {
                "success": False,
                "blocked": True,
                "needs_user_input": True,
                "awaiting": {
                    "failed_step": "ISSUE_OPEN",
                    "error": err,
                    "choices": ["retry", "skip", "abort"],
                    "suggestions": [
                        "Run `gh auth status`",
                        "Check the GitHub App with `sciencehands github-app check --repo OWNER/REPO`",
                        "Retry",
                    ],
                },
            }

        issue_url = (out.stdout or "").strip()

    # Best-effort: assign the human owner to the tracking Issue so accountability is
    # visible on GitHub. Applies whether the Issue was auto-created or passed in.
    # Never blocks delegation if assignment fails (e.g. the owner is a team member
    # but not yet a repo collaborator).
    if assignee and issue_url:
        a = gh(["issue", "edit", issue_url, "--add-assignee", assignee], timeout=60)
        if a.returncode != 0:
            print(
                f"[async_delegate_tool] could not assign '{assignee}' to "
                f"{issue_url}: {(a.stderr or '').strip()}"
            )

    outbox = _get_outbox_path()
    if not outbox.exists():
        return tool_fail_return(
            step="async_delegate_tool",
            msg="Outbox directory does not exist.",
            suggestion="Ensure the /workspace/outbox directory is accessible.",
            debug_info={"args": args},
        )
    outbox.mkdir(parents=True, exist_ok=True)
    json_payload = {
        "action": "launch_cosolver",
        "payload": {
            "task_description": task_description,
            "issue_url": issue_url,
            "identity": identity,
            "identity_class": identity_class,
            "assignee": assignee,
        },
    }
    _write_action(outbox, json_payload)
    return {
        "success": True,
        "blocked": False,
        "issue_url": issue_url,
        "message": f"Delegated task to cosolver: {task_description[:50]}... Tracking issue: {issue_url}",
    }


def delegate_to_swe_agent(args):
    """Delegate a small, non-scientific SWE task to an ephemeral swe-agent
    (coadvisor-only). Writes a `launch_swe_agent` outbox action."""
    task_description = args.get("task_description")
    if not task_description:
        return tool_fail_return(
            step="delegate_to_swe_agent",
            msg="Missing required field: task_description",
            suggestion="Describe the small SWE task for the swe-agent to perform.",
            debug_info={"args": args},
        )
    issue_url = (args.get("issue_url") or "").strip()
    if not issue_url:
        return tool_fail_return(
            step="delegate_to_swe_agent",
            msg="Missing required field: issue_url",
            suggestion="Open an issue for the task and pass its URL so task_intake can scope the branch.",
            debug_info={"args": args},
        )
    outbox = _get_outbox_path()
    payload = {
        "action": "launch_swe_agent",
        "payload": {"task_description": task_description, "issue_url": issue_url},
    }
    _write_action(outbox, payload)
    return {
        "success": True,
        "blocked": False,
        "message": (
            f"Delegated a small SWE task to a swe-agent: {task_description[:50]}... "
            "It will branch, make the change, and open a PR."
        ),
    }


def schedule_next_heartbeat(args):
    """Set the delay until the next team-management heartbeat (coadvisor-only).

    Writes a `schedule_next_heartbeat` outbox action; the daemon snaps the value
    onto the configured [min, max] half-hour grid before scheduling.
    """
    hours = args.get("hours")
    try:
        hours = float(hours)
    except (TypeError, ValueError):
        return tool_fail_return(
            step="schedule_next_heartbeat",
            msg=f"hours must be a number, got {hours!r}",
            suggestion="Pass hours as a number in [0.5, 6] (half-hour steps), e.g. 2.0.",
            debug_info={"args": args},
        )
    outbox = _get_outbox_path()
    outbox.mkdir(parents=True, exist_ok=True)
    payload = {"action": "schedule_next_heartbeat", "payload": {"hours": hours}}
    _write_action(outbox, payload)
    return {
        "success": True,
        "blocked": False,
        "message": (
            f"Scheduled the next team heartbeat in ~{hours}h "
            "(the daemon snaps this to the configured grid)."
        ),
    }


def post_issue_PR_comment(args):
    gh_token = load_github_token()
    if not gh_token:
        return tool_fail_return(
            step="post_issue_PR_comment",
            msg="GitHub token not available in communication MCP server process.",
            suggestion="Verify validity of the agent GH token",
            debug_info={},
        )
    issue_PR_url = args.get("issue_PR_url")
    comment = args.get("comment")
    username_tag = args.get("username_tag")
    if not issue_PR_url or not comment:
        return tool_fail_return(
            step="post_issue_PR_comment",
            msg="Missing required fields: issue_PR_url and comment",
            suggestion="Both GitHub issue/PR URL and comment content are required to post a comment.",
            debug_info={"args": args},
        )
    try:
        parts = issue_PR_url.split("/")
        owner = parts[3]
        repo_name = parts[4]
        issue_number = int(parts[6])
    except Exception as e:
        return tool_fail_return(
            step="post_issue_PR_comment",
            msg=f"Invalid issue_PR_url format: {e}",
            suggestion="Verify the GitHub issue/PR URL format (https://github.com/owner/repo/issues/N).",
            debug_info={"args": args},
        )
    # is the username_tag already in the comment? If not, prepend it
    if username_tag and username_tag not in comment:
        comment = f"{username_tag} {comment}"
    # Sign the comment so humans can tell which agent is speaking.
    # SCIENCEHANDS_IDENTITY is set for named cosolvers; fall back to a
    # role-based display name for the coadvisor and simulated_research_advisor.
    _ROLE_DISPLAY = {
        "coadvisor": "ScienceHands Coadvisor",
        "simulated_research_advisor": "Alex",
    }
    identity = os.environ.get("SCIENCEHANDS_IDENTITY", "").strip()
    if not identity:
        role = os.environ.get("SCIENCEHANDS_AGENT_ROLE", "").strip()
        identity = _ROLE_DISPLAY.get(role, "")
    if identity:
        comment += f"\n\n— *{identity}, Issue #{issue_number}*"
    comment += _get_call_cost_footer()
    try:
        post_comment(owner, repo_name, issue_number, body=comment, token=gh_token)
    except RuntimeError as e:
        return tool_fail_return(
            step="post_issue_PR_comment",
            msg=str(e),
            suggestion="Verify the GitHub token is valid and has permission to comment on this issue or pull request.",
            debug_info={"issue_PR_url": issue_PR_url},
        )
    return {
        "success": True,
        "blocked": False,
        "message": f"Posted comment to GitHub issue: {comment[:50]}...",
    }


def async_waiting_for_input():
    outbox = _get_outbox_path()
    if not outbox.exists():
        return tool_fail_return(
            step="async_waiting_for_input",
            msg="Outbox directory does not exist.",
            suggestion="Ensure the /workspace/outbox directory is accessible.",
            debug_info={},
        )
    outbox.mkdir(parents=True, exist_ok=True)
    json_payload = {
        "action": "update_status",
        "payload": {"status": "waiting"},
    }
    _write_action(outbox, json_payload)
    return {
        "success": True,
        "blocked": False,
        "message": "Waiting for input. Updated status in outbox.",
    }


def message_coadvisor(args):
    message = args.get("message")
    if not message:
        return tool_fail_return(
            step="message_coadvisor",
            msg="Missing required field: message",
            suggestion="A message to be sent to the coadvisor is required.",
            debug_info={"args": args},
        )
    outbox = _get_outbox_path()
    if not outbox.exists():
        return tool_fail_return(
            step="message_coadvisor",
            msg="Outbox directory does not exist.",
            suggestion="Ensure the /workspace/outbox directory is accessible.",
            debug_info={"args": args},
        )
    outbox.mkdir(parents=True, exist_ok=True)
    json_payload = {
        "action": "message_coadvisor",
        "payload": {"message": message},
    }
    _write_action(outbox, json_payload)
    return {
        "success": True,
        "blocked": False,
        "message": f"Wrote message to outbox for coadvisor: {message[:50]}...",
    }

def message_cosolver(args):
    message = args.get("message")
    issue_url = args.get("issue_url")
    if not message or not issue_url:
        return tool_fail_return(
            step="message_cosolver",
            msg="Missing required field: message or issue_url",
            suggestion="Both a message and an issue URL are required to send to the cosolver.",
            debug_info={"args": args},
        )
    outbox = _get_outbox_path()
    if not outbox.exists():
        return tool_fail_return(
            step="message_cosolver",
            msg="Outbox directory does not exist.",
            suggestion="Ensure the /workspace/outbox directory is accessible.",
            debug_info={"args": args},
        )
    outbox.mkdir(parents=True, exist_ok=True)
    json_payload = {
        "action": "message_cosolver",
        "payload": {"message": message, "issue_url": issue_url},
    }
    _write_action(outbox, json_payload)
    return {
        "success": True,
        "blocked": False,
        "message": f"Wrote message to outbox for cosolver on issue {issue_url}: {message[:50]}...",
    }