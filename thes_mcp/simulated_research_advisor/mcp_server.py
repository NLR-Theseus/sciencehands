"""MCP server for the ScienceHands Simulated Research Advisor (Alex).

Exposes the SAME communication/team-management tools as the coadvisor delegation
server, minus the cosolver/SWE delegation tools (the advisor does not directly
delegate to cosolvers).

The advisor may run as a DISTINCT GitHub identity (HUMAN_ADVISOR_GH_TOKEN). The
base_runner injects that token as GH_TOKEN/GITHUB_TOKEN into the process env before
this server starts, but the shared secrets.env (bind-mounted into every agent
container) exports the BOT's GH_TOKEN and is loaded via load_dotenv_into_environ,
which overrides os.environ. Without care, the advisor's MCP comments would post as
the bot while its terminal (gh) actions post as the advisor. Fixed the same way as
the human emulator: capture the injected token before loading secrets.env, restore
it after.
"""

import argparse
import logging
import os
from pathlib import Path

from fastmcp import FastMCP

from sciencehands.common import load_dotenv_into_environ, SECRETS_PATH
from thes_mcp.shared.research_tools import parse_ablate, register_tools

# Reuse the coadvisor's tool implementations verbatim — same handlers, same
# schemas, same docstrings. The advisor simply registers a subset.
from thes_mcp.coadvisor.delegation_mcp_server import (
    list_available_roles,
    post_issue_PR_comment,
    post_team_discussion_comment,
    schedule_next_heartbeat,
    submit_team_roster_and_plan_update,
)

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s"
)

mcp = FastMCP("simulated_research_advisor", mask_error_details=False)

# Tools the advisor gets. schedule_next_heartbeat is registered conditionally in
# main() (ablated in static heartbeat mode), matching the coadvisor server.
ADVISOR_TOOLS = {
    "post_issue_PR_comment": post_issue_PR_comment,
    "post_team_discussion_comment": post_team_discussion_comment,
    "submit_team_roster_and_plan_update": submit_team_roster_and_plan_update,
    "list_available_roles": list_available_roles,
}

register_tools(mcp, ADVISOR_TOOLS)


def main():
    parser = argparse.ArgumentParser(
        description="ScienceHands - Simulated Research Advisor MCP server"
    )
    parser.add_argument("--http", action="store_true", help="Serve over HTTP instead of stdio")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=5961)
    parser.add_argument(
        "--ablate",
        default=os.getenv("SCIENCEHANDS_ABLATE_TOOLS", ""),
        help="Comma-separated tool names to NOT register (for ablation experiments). "
        "The daemon ablates 'schedule_next_heartbeat' in static heartbeat mode.",
    )
    args = parser.parse_args()

    ablate = parse_ablate(args.ablate)
    if "schedule_next_heartbeat" in ablate:
        logging.info("schedule_next_heartbeat ablated (static heartbeat mode)")
    else:
        register_tools(mcp, {"schedule_next_heartbeat": schedule_next_heartbeat})

    # Alex may run as a distinct GitHub identity (HUMAN_ADVISOR_GH_TOKEN), injected
    # into the process env by base_runner. secrets.env is shared by every agent
    # container and exports the BOT's GH_TOKEN/GITHUB_TOKEN via
    # load_dotenv_into_environ, which overrides os.environ. Capture Alex's token
    # first and restore it after the load so MCP-posted comments use Alex's identity
    # rather than falling back to the bot token.
    advisor_gh = os.environ.get("GH_TOKEN")
    advisor_ghb = os.environ.get("GITHUB_TOKEN")
    secrets_path = SECRETS_PATH if SECRETS_PATH.exists() else Path("secrets.env")
    if secrets_path.exists():
        load_dotenv_into_environ(secrets_path)
    if advisor_gh:
        os.environ["GH_TOKEN"] = advisor_gh
    if advisor_ghb:
        os.environ["GITHUB_TOKEN"] = advisor_ghb

    if args.http:
        mcp.run(transport="http", host="127.0.0.1", port=8000)
    else:
        mcp.run()


if __name__ == "__main__":
    main()
