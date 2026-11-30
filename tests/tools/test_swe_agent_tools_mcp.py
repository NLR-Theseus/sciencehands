"""Smoke runner for tools exposed by thes_mcp/swe_agent/mcp_server.py.

This file is an integration-style script: it spins up
an OpenHands swe-agent and asks it to call each shared MCP tool with realistic
payloads.


Usage:
    # Run all scenarios
    python tests/tools/test_swe_agent_tools_mcp.py

    # Run a single scenario
    python tests/tools/test_swe_agent_tools_mcp.py --tool task_intake

    # Override project root and model
    python tests/tools/test_swe_agent_tools_mcp.py \
        --project-root /path/to/repo --tool task_intake
"""

import argparse
import os
from pathlib import Path

import pytest

from openhands.sdk import Conversation, LLM

from sciencehands.agents import ScienceHandsAgent
from sciencehands.common import load_yaml
from thes_mcp.shared.research_tools import SHARED_TOOLS

DEFAULT_REPO = "NLR-Theseus/empty-project-repo"
DEFAULT_ISSUE_URL = f"https://github.com/{DEFAULT_REPO}/issues/13"
DEFAULT_ISSUE_NUMBER = 13
EXPECTED_TOOL_NAMES = set(SHARED_TOOLS)

# Tool/scenario name -> prompt to execute
TOOL_PROMPTS = {
    "task_intake": (
        "Use the task_intake tool. "
        f"Pass repo='{DEFAULT_REPO}', "
        "research_question_or_task='Update the empty project with a smoke-test marker.', "
        f"issue_url='{DEFAULT_ISSUE_URL}', "
        "and domain_knowledge='Observed field degradation in humid, high-temperature climates. "
        "Initialize issue-scoped research context and the sciencehands branch.'"
    ),
    "open_or_update_pull_request": (
        "Use the open_or_update_pull_request tool. "
        "Pass title='[Smoke Test] Tropical exposure and Ag metallization resistance', "
        "body='Automated smoke test for opening or updating the research PR.', "
        f"and issue_number={DEFAULT_ISSUE_NUMBER}."
    )
}

def run_smoke(
    llm_model: str,
    project_root: str,
    tool: str | None,
    query: str | None,
    profile: str,
    *,
    skip_on_missing_env: bool = False,
) -> None:
    # ── Paths ───────────────────────────────────────────────────────────────────
    sciencehands_dir = Path(os.getcwd())
    swe_agent_config_path = (
        sciencehands_dir
        / "sciencehands"
        / "agents"
        / "config"
        / "swe-agent"
        / "default.yaml"
    )
    swe_agent_config = load_yaml(swe_agent_config_path)

    # ── Environment ──────────────────────────────────────────────────────────────
    if project_root == "":
        os.environ["PROJECT_ROOT"] = str(sciencehands_dir / "tests" / "workspace")
        # Create the workspace directory if it doesn't exist
        os.makedirs(os.environ["PROJECT_ROOT"], exist_ok=True)
        # clone into the empty test repo
        os.chdir(os.environ["PROJECT_ROOT"])
        if not os.path.exists("empty-project-repo"):
            os.system("git clone https://github.com/NLR-Theseus/empty-project-repo")
        os.environ["PROJECT_ROOT"] = os.path.join(
            os.environ["PROJECT_ROOT"], "empty-project-repo"
        )
        os.chdir(sciencehands_dir)
    else:
        os.environ["PROJECT_ROOT"] = project_root
    print(f"Set PROJECT_ROOT to {os.environ['PROJECT_ROOT']}")

    # ── LLM ──────────────────────────────────────────────────────────────────────
    llm = LLM(
        model=llm_model,
        api_key="sk-1234",
        base_url="http://0.0.0.0:4000",
    )

    # ── Determine which shared swe-agent tools to run ───────────────────────────
    tools_to_run = [tool] if tool else list(TOOL_PROMPTS.keys())
    unexpected_tools = set(TOOL_PROMPTS) - EXPECTED_TOOL_NAMES
    if unexpected_tools:
        raise RuntimeError(f"Prompts contain tools not exposed by SHARED_TOOLS: {unexpected_tools}")

    for tool_name in tools_to_run:
        prompt = TOOL_PROMPTS[tool_name]
        if query and tool:
            prompt = query

        agent_builder = ScienceHandsAgent(
            role="swe-agent",
            execution_environment=profile,
            agent_config=swe_agent_config,
            project_root=os.environ["PROJECT_ROOT"],
        )
        agent = agent_builder.create(llm=llm)

        conversation = Conversation(agent=agent, workspace=os.environ["PROJECT_ROOT"])

        print("=" * 100)
        print(f"Tool under test: {tool_name}")
        print(f"Prompt: {prompt}")
        print("=" * 100)
        conversation.send_message(prompt)
        conversation.run()


@pytest.mark.integration
@pytest.mark.llm
@pytest.mark.network
@pytest.mark.slow
def test_swe_agent_tools_mcp_smoke() -> None:
    run_smoke(
        llm_model="litellm_proxy/gpt-5-mini",
        project_root="",
        tool=None,
        query=None,
        profile="default_no_docker",
        skip_on_missing_env=True,
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Exercise individual swe-agent MCP tool calls via the OpenHands SDK."
    )
    parser.add_argument(
        "--llm",
        type=str,
        default="litellm_proxy/gpt-5-mini",
        help="LLM model to use for the agent.",
    )
    parser.add_argument(
        "--project-root",
        type=str,
        default="",
        help="Path to any git repo on your local machine to run ScienceHands out of.",
    )
    parser.add_argument(
        "--tool",
        type=str,
        choices=list(TOOL_PROMPTS.keys()),
        default=None,
        help="Which MCP tool to exercise. If omitted, runs all tools sequentially.",
    )
    parser.add_argument(
        "--query",
        type=str,
        default=None,
        help="Override the default prompt for the selected tool.",
    )
    parser.add_argument(
        "--profile",
        type=str,
        default="default_no_docker",
        help="ScienceHands swe-agent profile to use (default: default).",
    )
    args = parser.parse_args()

    run_smoke(
        llm_model=args.llm,
        project_root=args.project_root,
        tool=args.tool,
        query=args.query,
        profile=args.profile,
        skip_on_missing_env=False,
    )


if __name__ == "__main__":
    main()
