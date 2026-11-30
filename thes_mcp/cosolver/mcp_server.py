from typing import (
    Annotated,
    Any,
    Dict,
    Optional,
)
import argparse
import os
from pydantic import Field
import logging
from pathlib import Path
from fastmcp import FastMCP

from sciencehands.common import load_dotenv_into_environ, SECRETS_PATH
from sciencehands.handlers import call
from thes_mcp.shared.research_tools import SHARED_TOOLS, parse_ablate, register_tools

# Set up logging
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s"
)


mcp = FastMCP("cosolver", mask_error_details=False)


async def message_coadvisor(
    message: Annotated[
        str,
        Field(
            description="Message to send the coadvisor"
        ),
    ],
) -> Dict[str, Any]:
    """
    **What it does**
    - Save a JSON file to the outbox directory containing a message for the coadvisor.
    - The co-advisor is the orchestrator that delegates tasks.

    **When to use this tool**
    - Ask a question
    - Notify task successful completion
    - Notify task failure and error details
    - Request for re-plan or team discussion if needed, etc.

    **Input format**
    - message: A string containing the message to be sent.

    **Returns**
    A dictionary containing
    - the success status
    - blocked status
    - the message that was sent
    """
    return await call(
        "message_coadvisor",
        message=message,
    )


async def post_issue_PR_comment(
    issue_PR_url: Annotated[str, Field(description="GitHub issue/PR URL to comment on")],
    comment: Annotated[str, Field(description="Comment content to post on the issue")],
    username_tag: Annotated[
        Optional[str],
        Field(
            description="Optional tag to prepend to the comment to notify a specific (Human/Agent) user"
        ),
    ] = None,
) -> Dict[str, Any]:
    """
    **What it does**
    - Post a comment on a GitHub issue or PR
    - This can be used to keep the human user informed about the progress of the cosolver, or to ask for clarifications.

    **When to use this tool**
    - Use this tool at any point during the session to communicate directly on GitHub.
    - This tool allows to provide updates or ask questions.
    - This should be used sparingly to avoid spamming the issue or PR with too many comments.
    - Aim to provide meaningful updates or ask important questions when using this tool.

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
) -> Dict[str, Any]:
    """
    **What it does**
    - Posts a comment on the pinned "Team Roster and Discussion" GitHub Discussion thread.
    - Uses the existing team-discussion handler and GitHub Discussions GraphQL API.

    **When to use this tool**
    - Share substantive research updates, blockers requiring team input, or cross-task
      findings that are useful to the coadvisor and other team members.
    - Reply to a team discussion comment using its node id for a threaded reply.
    - Keep routine task progress and task-specific questions on your Issue/PR using
      `post_issue_PR_comment`; use the team discussion sparingly for team-wide context.
    - Do NOT use `post_issue_PR_comment` for the discussion thread.

    **Input format**
    - body: The markdown comment to post.
    - reply_to_comment_id (optional): node id of the parent comment for a threaded reply.

    **Returns**
    A dictionary with the success status, blocked status, and a message containing the
    posted comment URL.
    """
    return await call(
        "post_team_discussion_comment",
        body=body,
        reply_to_comment_id=reply_to_comment_id,
    )


async def graduate_memory(
    memory_summary: Annotated[
        str,
        Field(
            description=(
                "A short, self-contained summary of what you learned/did on THIS Issue "
                "(distilled from this Issue's AGENTS.md) that is reusable on your "
                "Identity's future tasks."
            )
        ),
    ],
) -> Dict[str, Any]:
    """
    **What it does**
    - Appends your summary to your Role's shared cross-issue memory
      (`.sciencehands/<your-identity>/memory.md`) in your checkout, so it is committed
      with your work and ships in the PR. No-op if you are a generic (identity-less) cosolver.

    **When to use this tool**
    - Once, near the end of a task (before/with opening your PR), to carry forward what
      this Issue taught you to your Identity's next task. Your Role memory is seeded back
      into `task_intake` on future tasks.

    **Input format**
    - memory_summary: a short, durable summary distilled from this Issue's AGENTS.md.

    **Returns**
    A dictionary with success/blocked status and a message (including the memory.md path).
    """
    return await call("graduate_memory", summary=memory_summary)


# @mcp.tool(name="async_waiting_for_input")
# async def async_waiting_for_input() -> Dict[str, Any]:
#     """
#     **What it does**
#     - Save a JSON file with a NoOp outbox message indicating that the cosolver is waiting for input from the human user on GitHub.

#     **When to use this tool**
#     - Call this tool frequently
#     - Take this action instead of proactively commenting in GitHub or delegating to the cosolver when it is not appropriate.
#     - When the cosolver needs human input or has nothing to do until the next GitHub trigger

#     **Input format**
#     - No input required

#     **Returns**
#     A dictionary containing
#     - the success status
#     - blocked status
#     - the message indicating that the cosolver is waiting for input.
#     """
#     return await call("async_waiting_for_input")


# Tools unique to this server (the shared research/PR tools come from SHARED_TOOLS).
# `graduate_memory` is cosolver-only (identity/memory), so it is NOT in SHARED_TOOLS
SERVER_TOOLS = {
    "post_issue_PR_comment": post_issue_PR_comment,
    "post_team_discussion_comment": post_team_discussion_comment,
    "message_coadvisor": message_coadvisor,
    "graduate_memory": graduate_memory,
}


def main():
    # print("Starting Solve MCP server...", flush=True)
    parser = argparse.ArgumentParser(
        description="ScienceHands - GitHub Research MCP server"
    )
    parser.add_argument(
        "--http", action="store_true", help="Serve over HTTP instead of stdio"
    )
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=5959)
    parser.add_argument(
        "--ablate",
        default=os.getenv("SCIENCEHANDS_ABLATE_TOOLS", ""),
        help="Comma-separated tool names to NOT register (for ablation experiments).",
    )

    args = parser.parse_args()

    ablate = parse_ablate(args.ablate)
    register_tools(mcp, SHARED_TOOLS, ablate=ablate)
    register_tools(mcp, SERVER_TOOLS, ablate=ablate)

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
