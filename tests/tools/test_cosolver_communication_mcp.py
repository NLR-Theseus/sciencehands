"""Smoke runner for tools exposed by thes_mcp/cosolver/mcp_server.py.

This file is an integration-style script (not pytest-style unit tests): it spins up
an OpenHands cosolver agent in DockerWorkspace and asks it to call MCP tools with
realistic payloads.

LLM_BASE_URL overrides the container-facing LiteLLM URL, including gateway IPs.
Set SCIENCEHANDS_HOME to the deployment containing the agent secrets.env file.

Usage:
    # Run all scenarios for both profiles
    python tests/tools/test_cosolver_communication_mcp.py

    # Run all scenarios for one profile
    python tests/tools/test_cosolver_communication_mcp.py --profile delegation

    # Run a single scenario (tool must exist in selected profile)
    python tests/tools/test_cosolver_communication_mcp.py --tool message_coadvisor
"""


import argparse
import os
from pathlib import Path
import random 

import pytest

from openhands.sdk import Conversation, LLM, MCPToolObservation
from openhands.sdk.event import ObservationEvent
from openhands.workspace import DockerWorkspace

from sciencehands import paths
from sciencehands.agents import ScienceHandsAgent
from sciencehands.common import detect_platform, load_yaml

DEFAULT_REPO = "NLR-Theseus/empty-project-repo"
DEFAULT_SERVER_IMAGE = os.getenv("SCIENCEHANDS_AGENT_SERVER_IMAGE")

# Profile -> tool/scenario name -> prompt to execute.
# These cover both MCP servers configured in cosolver/default.yaml:
# - default profile uses the cosolver server
# - delegation profile uses the delegation server
PROFILE_TOOL_PROMPTS = {
    "default": {
        "post_issue_PR_comment": (
            "Use the post_issue_PR_comment tool. "
            "Pass issue_PR_url='https://github.com/{repo}/issues/1', "
            "comment='Automated smoke test update from cosolver default profile.', "
            "and username_tag='@sciencehands-bot'."
        ),
        "graduate_memory": (
            "Use the graduate_memory tool. "
            "Pass memory_summary='Automated smoke test: reusable MCP argument validation.'"
        ),
    },
    "delegation": {
        "message_coadvisor": (
            "Use the message_coadvisor tool. "
            "Pass message='Automated smoke test update from cosolver delegation profile: completed first-pass analysis and awaiting next task.'."
        ),
        # "async_waiting_for_input": (
        #     "Use the async_waiting_for_input tool with no arguments."
        # ),
    },
}
PROFILE_SERVER_NAMES = {
    "default": "cosolver",
    "delegation": "delegation",
}
ALL_TOOL_NAMES = sorted(
    {
        tool_name
        for profile_prompts in PROFILE_TOOL_PROMPTS.values()
        for tool_name in profile_prompts.keys()
    }
)


def _setup_container(workspace: DockerWorkspace, repo: str, gh_token: str) -> None:
    """Prepare container for MCP execution and outbox-based actions."""
    owner, repo_name = repo.split("/", 1)
    auth_url = f"https://x-access-token:{gh_token}@github.com/{owner}/{repo_name}.git"

    workspace.execute_command("git config --global credential.helper store")
    workspace.execute_command(
        f"echo 'https://x-access-token:{gh_token}@github.com' > ~/.git-credentials"
    )
    workspace.execute_command("git config --global user.name 'ScienceHands Agent'")
    workspace.execute_command(
        "git config --global user.email 'sciencehands@noreply.github.com'"
    )
    workspace.execute_command(f"echo 'export GH_TOKEN={gh_token}' >> ~/.bashrc")
    workspace.execute_command(f"echo 'export GITHUB_TOKEN={gh_token}' >> ~/.bashrc")

    workspace.execute_command("mkdir -p /workspace/project")
    workspace.execute_command("mkdir -p /workspace/outbox")
    workspace.execute_command("rm -f /workspace/outbox/*.json")

    # Clone the target repo if absent so agent workspace has a real git checkout.
    workspace.execute_command(
        f"if [ ! -d /workspace/project/{repo_name}/.git ]; then git clone {auth_url} /workspace/project/{repo_name}; fi"
    )

def run_smoke(
    llm_model: str,
    repo: str,
    profile: str,
    tool: str | None,
    query: str | None,
    server_image: str | None,
    host_port: int,
    *,
    skip_on_missing_env: bool = False,
) -> None:
    sciencehands_dir = Path(os.getcwd())
    cosolver_config_path = (
        sciencehands_dir
        / "sciencehands"
        / "agents"
        / "config"
        / "cosolver"
        / "default.yaml"
    )
    cosolver_config = load_yaml(cosolver_config_path)

    gh_token = os.getenv("GH_TOKEN", "") or os.getenv("GITHUB_TOKEN", "")
    if not gh_token:
        msg = "GH_TOKEN or GITHUB_TOKEN must be set for cosolver MCP smoke tests"
        if skip_on_missing_env:
            pytest.skip(msg)
        raise RuntimeError(msg)
    if not server_image:
        msg = "SCIENCEHANDS_AGENT_SERVER_IMAGE must be set for cosolver MCP smoke tests"
        if skip_on_missing_env:
            pytest.skip(msg)
        raise RuntimeError(msg)

    llm = LLM(
        model=llm_model,
        api_key="sk-1234",
        base_url=os.environ.get("LLM_BASE_URL", "http://host.docker.internal:4000"),
    )

    profiles_to_run = (
        ["default"] if profile == "default" else [profile]
    )

    mount_dir = f"{sciencehands_dir}/thes_mcp:/workspace/thes_mcp"
    secrets_path = paths.sciencehands_home() / "secrets.env"
    if not secrets_path.is_file():
        raise RuntimeError(
            f"Agent secrets file must be a regular file: {secrets_path}. "
            "Set SCIENCEHANDS_HOME to the deployment containing secrets.env."
        )
    secrets_dir = f"{secrets_path}:/run/secrets/secrets.env:ro"
    system_prompt_dir = (
        f"{sciencehands_dir}/sciencehands/agents/prompts/cosolver:"
        "/workspace/agents/prompts/cosolver"
    )
    shared_prompts_dir = (
        f"{sciencehands_dir}/sciencehands/agents/prompts/shared:"
        "/workspace/agents/prompts/shared"
    )
    skills_dir = (
        f"{sciencehands_dir}/sciencehands/skills/cosolver:/workspace/skills/cosolver"
    )

    with DockerWorkspace(
        server_image=server_image,
        host_port=host_port,
        platform=detect_platform(),
        volumes=[
            mount_dir,
            system_prompt_dir,
            shared_prompts_dir,
            skills_dir,
            secrets_dir,
        ],
    ) as workspace:
        _setup_container(workspace, repo, gh_token)

        matched_any_scenario = False

        for profile_name in profiles_to_run:
            profile_prompts = PROFILE_TOOL_PROMPTS[profile_name]
            tool_names = [tool] if tool else list(profile_prompts.keys())
            agent_builder = ScienceHandsAgent(
                role="cosolver",
                execution_environment=profile_name,
                docker_volume="/workspace",
                agent_config=cosolver_config,
            )
            agent = agent_builder.create(llm=llm)

            for tool_name in tool_names:
                if tool_name not in profile_prompts:
                    print(
                        f"Skipping tool '{tool_name}' for profile '{profile_name}' "
                        "(tool not exposed by that profile's MCP server)."
                    )
                    continue
                matched_any_scenario = True

                prompt = profile_prompts[tool_name].format(repo=repo)
                if query and tool:
                    prompt = query

                conversation = Conversation(agent=agent, workspace=workspace)

                print("=" * 100)
                print(f"Profile under test: {profile_name}")
                print(f"MCP server under test: {PROFILE_SERVER_NAMES[profile_name]}")
                print(f"Tool under test: {tool_name}")
                print(f"Prompt: {prompt}")
                print("=" * 100)
                conversation.send_message(prompt)
                conversation.run()

                if tool_name == "graduate_memory":
                    conversation.state.events.reconcile()
                    observations = [
                        event.observation
                        for event in conversation.state.events
                        if isinstance(event, ObservationEvent)
                        and isinstance(event.observation, MCPToolObservation)
                        and event.tool_name == tool_name
                    ]
                    if not observations:
                        raise AssertionError(
                            "graduate_memory produced no MCP tool observation"
                        )
                    if observations[-1].is_error:
                        raise AssertionError(
                            "graduate_memory MCP tool observation reported an error: "
                            f"{observations[-1]}"
                        )

                if tool_name in {
                    "message_coadvisor",
                    # "async_waiting_for_input",
                }:
                    outbox_listing = workspace.execute_command(
                        "find /workspace/outbox -maxdepth 1 -type f -name '*.json' | sort"
                    )
                    print(f"Outbox JSON files after {tool_name}: {outbox_listing}")

        if tool and not matched_any_scenario:
            raise RuntimeError(
                f"Tool '{tool}' is not available in selected profile(s): {profiles_to_run}"
            )


@pytest.mark.integration
@pytest.mark.docker
@pytest.mark.llm
@pytest.mark.network
@pytest.mark.slow
def test_cosolver_communication_mcp_smoke() -> None:
    random_host_port = random.randint(8000, 9000)
    run_smoke(
        llm_model="litellm_proxy/gpt-5-mini",
        repo=DEFAULT_REPO,
        profile="default",
        tool=None,
        query=None,
        server_image=DEFAULT_SERVER_IMAGE,
        host_port=random_host_port,
        skip_on_missing_env=True,
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Exercise individual cosolver_communication MCP tool calls via the OpenHands SDK in DockerWorkspace."
    )
    parser.add_argument(
        "--llm",
        type=str,
        default="litellm_proxy/us.anthropic.claude-sonnet-4-5-20250929-v1:0",
        help="LLM model to use for the agent.",
    )
    parser.add_argument(
        "--repo",
        type=str,
        default=DEFAULT_REPO,
        help="GitHub repo in owner/name format used for container workspace context.",
    )
    parser.add_argument(
        "--profile",
        type=str,
        choices=["default"],
        default="default",
        help="Which cosolver profile(s) to exercise.",
    )
    parser.add_argument(
        "--tool",
        type=str,
        choices=ALL_TOOL_NAMES,
        default=None,
        help="Which MCP tool scenario to exercise. If omitted, runs all scenarios for selected profile(s).",
    )
    parser.add_argument(
        "--query",
        type=str,
        default=None,
        help="Override the default prompt for the selected tool.",
    )
    parser.add_argument(
        "--server-image",
        type=str,
        default=DEFAULT_SERVER_IMAGE,
        help="Agent-server Docker image for DockerWorkspace.",
    )
    parser.add_argument(
        "--host-port",
        type=int,
        default=8010,
        help="Host port used by DockerWorkspace agent server.",
    )
    args = parser.parse_args()

    run_smoke(
        llm_model=args.llm,
        repo=args.repo,
        profile=args.profile,
        tool=args.tool,
        query=args.query,
        server_image=args.server_image,
        host_port=args.host_port,
        skip_on_missing_env=False,
    )


if __name__ == "__main__":
    main()
