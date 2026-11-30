"""ScienceHands ``swe_agent`` MCP server.

A minimal server that exposes only the **shared** research/PR tools —
``task_intake`` and ``open_or_update_pull_request`` — i.e. the git plumbing an
agent needs to branch, commit, and open a PR. It registers *nothing else*
(unlike the cosolver server, which also registers cosolver-specific tools such as
``post_issue_PR_comment`` / ``message_coadvisor``).

Used by the swe-agent, which just branches, makes a small change, and opens a PR.
The tools themselves are defined once in ``thes_mcp/shared/research_tools.py`` and
attached here via ``register_tools`` — mirroring how the cosolver server registers
the same ``SHARED_TOOLS``.
"""

import argparse
import logging
import os
from pathlib import Path

from fastmcp import FastMCP

from sciencehands.common import SECRETS_PATH, load_dotenv_into_environ
from thes_mcp.shared.research_tools import SHARED_TOOLS, parse_ablate, register_tools

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s"
)

mcp = FastMCP("swe_agent", mask_error_details=False)


def main():
    parser = argparse.ArgumentParser(
        description="ScienceHands - swe_agent MCP server (shared git/PR tools only)"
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

    register_tools(mcp, SHARED_TOOLS, ablate=parse_ablate(args.ablate))

    if not SECRETS_PATH.exists():
        secrets_path = Path("secrets.env")  # fallback to current dir for testing
    else:
        secrets_path = SECRETS_PATH
    if secrets_path.exists():
        load_dotenv_into_environ(secrets_path)

    if args.http:
        mcp.run(transport="http", host=args.host, port=args.port)
    else:
        # For OpenHands runtime MCP (recommended)
        mcp.run()


if __name__ == "__main__":
    main()
