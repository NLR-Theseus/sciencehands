from typing import Annotated, Any, Dict, Optional

import argparse
import os
from pydantic import Field
import logging
from pathlib import Path
from fastmcp import FastMCP

from sciencehands.common import load_dotenv_into_environ, SECRETS_PATH
from sciencehands.handlers import call
from thes_mcp.shared.research_tools import parse_ablate, register_tools

# Set up logging
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s"
)


mcp = FastMCP("coadvisor", mask_error_details=False)


# NOTE: tool functions below are intentionally NOT decorated with @mcp.tool.
# Registration happens once in main() via register_tools() (a plain
# `mcp.tool(name=...)(fn)` statement whose return value is discarded). This
# keeps each module-level name bound to the RAW async function, so other role
# servers (e.g. thes_mcp.simulated_research_advisor.mcp_server) can import and re-register
# the exact same functions. The `@mcp.tool` decorator, by contrast, REBINDS the
# name to a FunctionTool wrapper under the fastmcp shipped in the agent-server
# image (2.12.x) — importing that and re-decorating raises
# "First argument to @tool must be a function...".
async def async_delegate_tool(
    task_description: Annotated[
        str,
        Field(description="What the cosolver should do")
    ],
    repo: Annotated[
        str,
        Field(description="GitHub repository in owner/repo format for the task")
    ],
    issue_url: Annotated[
        Optional[str],
        Field(description="Optional pre-existing GitHub Issue URL for the cosolver")
    ] = None,
    assignee: Annotated[
        Optional[str],
        Field(
            description=(
                "GitHub login of the human OWNER to assign to the tracking Issue "
                "(e.g. `github-user-046`). Pass the owner you established for this "
                "task so accountability is visible on GitHub. Best-effort: assignment "
                "is skipped with a warning if the user cannot be assigned."
            )
        ),
    ] = None,
    identity: Annotated[
        Optional[str],
        Field(
            description=(
                "Optional team Identity (Role) to delegate to — the `team.json` id of "
                "a persistent AI team member (e.g. `OrganicChemistryLiteratureAgent`). "
                "Use `list_available_roles` to see recruited Identities. Pass the id of "
                "the Identity whose expertise fits the task so work routes to that team "
                "member (its memory and reputation carry across Issues). Leave blank for "
                "a generic one-off cosolver that does not join the team roster."
            )
        ),
    ] = None,
    identity_class: Annotated[
        Optional[str],
        Field(
            description=(
                "The chosen Identity's capability template (e.g. `literature_agent`), "
                "from `list_available_roles` / the member's `team.json` `identity_class`. "
                "This is what the cosolver is actually BUILT from (its specialization "
                "prompt/skills). Pass it whenever you pass `identity`."
            )
        ),
    ] = None,
) -> Dict[str, Any]:
    """Asynchronously delegate a task to a cosolver agent.
    
    **What it does**
    - Save a JSON file to the outbox directory to delegate a task to a cosolver agent.
    - **This tool ITSELF creates the GitHub Issue that scopes and tracks the delegated task**
      (when no `issue_url` is given). That auto-created Issue *is* the tracking Issue — you do
      not need a separate one.
    - A Cosolver is a scientific research agent that executes specific tasks (indicated in the task description).

    **When to use this tool**
    - Use this tool to assign any research question or task that would require more effort than a quick response
        (e.g. "Investigate the error in the logs and try to fix it" or "Run an experiment to test hypothesis X").

    **Input format**
    - task_description: Required.
        * A clear description of the *substantive work* you want the cosolver to perform
          (e.g. "Conduct a literature review on the effects of x on y").
        * **Do NOT make "create a GitHub Issue" the task.** This tool already creates the tracking
          Issue for you; asking the agent to create one produces a redundant second Issue. Describe
          the actual research/engineering work — the agent does it *within* the Issue this tool opens.
        * This should be as specific as possible to guide the cosolver's actions.
        * Do not recommend a specific branch name; the cosolver will create a branch based on the task description.
    - repo: Required.
        * The GitHub repository in "owner/repo" format where the project is located.
    - issue_url: Optional.
        * A GitHub URL of an *existing Issue* (Not PR) which the delegated agent is scoped/tasked on.
        * Leave blank if no Issue exists yet for this task.
    - assignee: Optional but recommended.
        * GitHub login of the human OWNER for this task (e.g. "jaredwillard046-wq").
        * The tracking Issue is assigned to them so accountability is visible on GitHub.
        * Pass the owner you established for the task; always set this for owned work.

    **Returns**
    A dictionary containing
    - the success status
    - blocked status
    - the message that was sent.
    """
    return await call(
        "async_delegate_tool",
        task_description=task_description,
        repo=repo,
        issue_url=issue_url,
        assignee=assignee,
        identity=identity,
        identity_class=identity_class,
    )

async def message_cosolver(
    message: Annotated[
        str,
        Field(
            description="Message to send the cosolver"
        ),
    ],
    issue_url: Annotated[
        str,
        Field(
            description="GitHub issue URL for context"
        ),
    ],
) -> Dict[str, Any]:
    """
    **What it does**
    - Save a JSON file to the outbox directory containing a message for the cosolver.
    - The cosolver is the  research agent that executes tasks delegated by the coadvisor.

    **When to use this tool**
    - Request a status update on a delegated task
    - Forward a GitHub issue or PR comment to the cosolver

    **Input format**
    - message: A string containing the message to be sent.
    - issue_url: The URL of the Cosolver's GitHub issue or pull request

    **Returns**
    A dictionary containing
    - the success status
    - blocked status
    - the message that was sent
    """
    return await call(
        "message_cosolver",
        message=message,
        issue_url=issue_url,
    )


async def delegate_to_swe_agent(
    task_description: Annotated[
        str, Field(description="The small, non-scientific SWE task to perform")
    ],
    issue_url: Annotated[
        str,
        Field(description="GitHub issue URL that scopes the task (required for task_intake)."),
    ],
) -> Dict[str, Any]:
    """
    **What it does**
    - Delegates a small, non-scientific software task to an ephemeral **swe-agent**:
      a generic SWE worker that branches, makes the change, and opens a PR.
    - The swe-agent does NOT appear on the team roster and is not for scientific work.

    **When to use this tool**
    - For routine engineering chores that don't need a cosolver's scientific depth:
      dependency bumps, config/CI tweaks, small refactors, lint/test fixes, docs edits.
    - Use `async_delegate_tool` (cosolver) instead for any scientifically intensive task.

    **Input format**
    - task_description: a clear, self-contained description of the small task.
    - issue_url (optional): a GitHub issue URL for context, if the task relates to one.

    **Returns**
    A dictionary with the success status, blocked status, and a message confirming the
    delegation. Spawning is subject to the per-repo `max_swe_agents` cap.
    """
    return await call(
        "delegate_to_swe_agent",
        task_description=task_description,
        issue_url=issue_url,
    )


async def post_issue_PR_comment(
    issue_PR_url: Annotated[str, Field(description="GitHub issue/PR URL to comment on")],
    comment: Annotated[str, Field(description="Comment content to post on the issue or PR")],
    username_tag: Annotated[
        Optional[str],
        Field(
            description="Optional tag to prepend to the comment to notify a specific (Human/Agent) user"
        ),
    ] = None,
) -> Dict[str, Any]:
    """
    **What it does**
    - Post agent response as a comment on a GitHub issue or PR.
    - Keep a human user informed about progress or to ask for clarifications.

    **When to use this tool**
    - The coadvisor can use this tool at any point to communicate directly on GitHub Issues or PRs.
    - This tool allows the coadvisor to move a co-working workflow along, provide updates, or ask questions.
    - The coadvisor should aim to provide meaningful updates or ask important questions when using this tool.

    **Input format**
    - issue_PR_url: The URL of the GitHub issue or pull request where the comment should be posted.
    - comment: The content of the comment to be posted on the GitHub issue or pull request.
    - username_tag (optional): An optional string to tag a specific user (human or agent)
            in the comment for notification purposes. This directs the comment to the intended recipient.

    **Returns**
    A dictionary containing
    - the success status
    - blocked status
    - the message indicating the result of the comment posting action.
    """
    return await call(
        "post_issue_PR_comment",
        issue_PR_url=issue_PR_url,
        comment=comment,
        username_tag=username_tag,
    )


async def post_team_discussion_comment(
    body: Annotated[str, Field(description="Markdown body of the comment to post")],
    reply_to_comment_id: Annotated[
        Optional[str],
        Field(
            description=(
                "Optional GitHub node id of the discussion comment to reply to, "
                "for a threaded reply. Omit for a top-level comment."
            )
        ),
    ] = None,
    heartbeat_update: Annotated[
        bool,
        Field(
            description=(
                "Set true for a useful update after a team_heartbeat trigger. "
                "The tool creates or finds the stable heartbeat anchor and replies "
                "to it, ignoring reply_to_comment_id."
            )
        ),
    ] = False,
) -> Dict[str, Any]:
    """
    **What it does**
    - Posts a comment on the pinned "Team Roster and Discussion" GitHub Discussion thread.
    - Uses the GitHub Discussions GraphQL API. The REST issue-comment endpoint 404s for
      discussions, so this is the ONLY correct way to reply on that thread.

    **When to use this tool**
    - To reply to a `discussion_comment` trigger, or to post a status snapshot on the
      pinned team thread after a roster change.
    - For a useful update after a `team_heartbeat` trigger, set `heartbeat_update=true`.
      The tool creates or finds the stable heartbeat anchor and posts the update as its
      reply. Do not post heartbeat updates as top-level comments.
    - Do NOT use `post_issue_PR_comment` for the discussion thread — use this instead.
    - For a request that arrived on a regular Issue/PR (the wrong channel), do NOT use this
      tool; redirect via `post_issue_PR_comment` per the channel guard.

    **Input format**
    - body: The markdown comment to post.
    - reply_to_comment_id (optional): node id of the parent comment for a threaded reply.
    - heartbeat_update (optional, default false): use the stable heartbeat reply thread.

    **Returns**
    A dictionary with the success status, blocked status, and a message containing the
    posted comment URL.
    """
    return await call(
        "post_team_discussion_comment",
        body=body,
        reply_to_comment_id=reply_to_comment_id,
        heartbeat_update=heartbeat_update,
    )


async def submit_team_roster_and_plan_update(
    team_json: Annotated[
        str,
        Field(
            description=(
                "The COMPLETE updated team.json content as a JSON array string "
                "(all members, not a diff)."
            )
        ),
    ],
    team_plan_md: Annotated[
        str,
        Field(
            description=(
                "The COMPLETE updated team_plan.md content as a Markdown string "
                "(all tasks, not a diff)."
            )
        ),
    ],
    change_summary: Annotated[
        str,
        Field(
            description="One-line summary of the change, used as the PR title."
        ),
    ],
    base_commit: Annotated[
        str,
        Field(
            description=(
                "Full commit SHA from git rev-parse HEAD, captured after safely "
                "refreshing the default branch and BEFORE reading the team files "
                "and preparing this update."
            )
        ),
    ],
) -> Dict[str, Any]:
    """
    **What it does**
    - Validates the supplied team.json (unique ids, resolvable advisorIds, no advisor
      cycles, valid personType, well-formed plan.githubIssues) and, if valid, opens a
      pull request that updates `team.json` at the repo root.
    - The change is made on a fresh branch in an isolated worktree and a PR is opened
      against the default branch. It NEVER commits to the default branch directly, and
      it does not disturb your current working checkout.

    **When to use this tool**
        - Any time you need to add, remove, or modify a team member or planned task, reassign advisors, or
            reconcile AI Identity `plan.githubIssues` during a team heartbeat. GitHub Actions syncs human
            issue assignments and work branches directly from GitHub.
    - First safely refresh the default branch, capture `git rev-parse HEAD`, read
      `team.json` and `team_plan.md`, then construct the full updated array.

    **Input format**
    - team_json: the entire updated roster as a JSON array string. Every member object
      should keep all fields (use empty strings for unknowns), including `github_id`.
    - team_plan_md: the entire updated team_plan.md content as a Markdown string. Every task
      should keep all fields (use empty strings for unknowns).
    - change_summary: a short description of what changed (becomes the PR title).
    - base_commit: the full SHA captured before reading the team files. If either
      remote file changed since that revision, submission is blocked. Refresh,
      reread and reconcile both files; never just change the SHA on a stale payload.

    **Returns**
    A dictionary with the success status, blocked status, and a message. On validation
    failure it returns blocked=True with the specific errors to fix; on success the
    message contains the opened PR URL. After it succeeds, tell the user the change is
    pending review and will render once the PR is merged.
    """
    return await call(
        "submit_team_roster_and_plan_update",
        team_json=team_json,
        team_plan_md=team_plan_md,
        change_summary=change_summary,
        base_commit=base_commit,
    )


async def schedule_next_heartbeat(
    hours: Annotated[
        float,
        Field(
            description=(
                "Delay in hours until the next team-management heartbeat. The "
                "daemon snaps this onto the configured grid (default [0.5, 6] in "
                "0.5h steps). Choose a shorter delay when the repo is busy, a "
                "longer one when it is quiet."
            )
        ),
    ],
) -> Dict[str, Any]:
    """
    **What it does**
    - Sets when the daemon should fire the NEXT `team_heartbeat` trigger to you.
    - The value is snapped onto the configured half-hour grid (default 0.5–6h).

    **When to use this tool**
    - Call this exactly once at the END of handling each `team_heartbeat` trigger,
      after you have assessed repo activity and made any roster/discussion updates.
    - Pick the delay from how much changed since the last beat: busy → shorter,
      quiet → longer (up to the max).

    **Input format**
    - hours: a number in the configured range (default 0.5 to 6.0).

    **Returns**
    A dictionary with the success status, blocked status, and a message confirming
    the scheduled delay.
    """
    return await call("schedule_next_heartbeat", hours=hours)


async def list_available_roles() -> Dict[str, Any]:
    """
    **What it does**
    - Lists the AI team-member **Identities** already on the roster (with their
      `identity_class`, expertise, reputation, and currently-assigned Issues) and
      the **recruitable capability templates** you can instantiate a new Identity from.

    **When to use this tool**
    - Before delegating: to pick an existing Identity whose expertise fits the task,
      so work routes to an established team member rather than a fresh anonymous agent.
    - When assembling or expanding the team: to see which capability templates are
      available to recruit a new persistent AI team member from (a roster PR).

    **Input format**
    - No input required.

    **Returns**
    A dictionary with `recruited_identities` (existing AI team members) and
    `recruitable_identity_classes` (Identity Classes you can recruit a new team member from).
    """
    return await call("list_available_roles")


# @mcp.tool(name="async_waiting_for_input")
# async def async_waiting_for_input() -> Dict[str, Any]:
#     """
#     **What it does**
#     - Save a JSON file with a NoOp outbox message indicating that the coadvisor is waiting for input from the human user on GitHub.

#     **When to use this tool**
#     - Call this tool frequently
#     - Take this action instead of proactively commenting in GitHub or delegating to the cosolver when it is not appropriate.
#     - When the coadvisor needs human input or has nothing to do until the next GitHub trigger

#     **Input format**
#     - No input required

#     **Returns**
#     A dictionary containing
#     - the success status
#     - blocked status
#     - the message indicating that the coadvisor is waiting for input.
#     """
#     return await call("async_waiting_for_input")


# The coadvisor's full tool surface (name -> raw async fn). schedule_next_heartbeat
# is included but ablatable via --ablate (meaningless in static heartbeat mode).
# The simulated_research_advisor server imports a subset of these same functions.
COADVISOR_TOOLS = {
    "async_delegate_tool": async_delegate_tool,
    "message_cosolver": message_cosolver,
    "delegate_to_swe_agent": delegate_to_swe_agent,
    "post_issue_PR_comment": post_issue_PR_comment,
    "post_team_discussion_comment": post_team_discussion_comment,
    "submit_team_roster_and_plan_update": submit_team_roster_and_plan_update,
    "schedule_next_heartbeat": schedule_next_heartbeat,
    "list_available_roles": list_available_roles,
}


def main():
    # print("Starting Solve MCP server...", flush=True)
    parser = argparse.ArgumentParser(
        description="ScienceHands - Coadvisor Async Communication MCP server"
    )
    parser.add_argument(
        "--http", action="store_true", help="Serve over HTTP instead of stdio"
    )
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=5959)
    parser.add_argument(
        "--ablate",
        default=os.getenv("SCIENCEHANDS_ABLATE_TOOLS", ""),
        help="Comma-separated tool names to NOT register (for ablation experiments). "
        "The daemon ablates 'schedule_next_heartbeat' in static heartbeat mode.",
    )

    args = parser.parse_args()

    # Register the tool surface, skipping any ablated names. schedule_next_heartbeat
    # is the only ablatable tool here — it is meaningless in static heartbeat mode,
    # where the daemon controls cadence.
    ablate = parse_ablate(args.ablate)
    if "schedule_next_heartbeat" in ablate:
        logging.info("schedule_next_heartbeat ablated (static heartbeat mode)")
    register_tools(mcp, COADVISOR_TOOLS, ablate=ablate)

    if not SECRETS_PATH.exists():
        secrets_path = Path("secrets.env")  # fallback to current dir for testing
    else:
        secrets_path = SECRETS_PATH
    if secrets_path.exists():
        load_dotenv_into_environ(secrets_path)

    if args.http:
        # For local dev: curl POST /mcp/tools/call ...
        # mcp.run_http(host=args.host, port=args.port)
        mcp.run(transport="http", host="127.0.0.1", port=8000)
    else:
        # For OpenHands runtime MCP (recommended)
        mcp.run()


if __name__ == "__main__":
    main()
