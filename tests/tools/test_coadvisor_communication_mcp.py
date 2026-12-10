"""Integration smoke test for tools exposed by thes_mcp/coadvisor/mcp_server.py.

Spins up an OpenHands coadvisor agent in DockerWorkspace and asks it to call
MCP tools with realistic payloads.

LLM_BASE_URL overrides the container-facing LiteLLM URL, including gateway IPs.

Run:
    pytest tests/tools/test_coadvisor_communication_mcp.py --run-integration -s
"""


import os
from pathlib import Path

import pytest

from openhands.sdk import Conversation, LLM
from openhands.workspace import DockerWorkspace

from sciencehands import settings
from sciencehands.agents import ScienceHandsAgent
from sciencehands.common import detect_platform, load_yaml
from tests.live_support import configured_llm_base_url, require_live_environment

DEFAULT_REPO = "NLR-Theseus/empty-project-repo"
DEFAULT_ISSUE_URL = f"https://github.com/{DEFAULT_REPO}/issues/13"

# Tool/scenario name -> prompt to execute
TOOL_PROMPTS = {
    "async_delegate_tool": (
        "Use the async_delegate_tool tool. "
        "Pass task_description='Investigate potential causes of elevated series resistance and summarize top 3 hypotheses with evidence.', "
        f"and issue_url='{DEFAULT_ISSUE_URL}'."
    ),
    "post_issue_PR_comment": (
        "Use the post_issue_PR_comment tool. "
        f"Pass issue_PR_url='{DEFAULT_ISSUE_URL}' and "
        "comment='Automated smoke test: coadvisor proactive status update.'"
    ),
    # "async_waiting_for_input": (
    #     "Use the async_waiting_for_input tool with no arguments."
    # ),
}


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
    workspace.execute_command("rm -f /workspace/outbox/action_*.json")

    # Clone the target repo if absent so agent workspace has a real git checkout.
    workspace.execute_command(
        f"if [ ! -d /workspace/project/{repo_name}/.git ]; then git clone {auth_url} /workspace/project/{repo_name}; fi"
    )

def run_smoke(
    llm_model: str,
    repo: str,
    issue_url: str,
    tool: str | None,
    query: str | None,
    server_image: str,
    host_port: int | None,
    tmp_path: Path,
) -> None:
    sciencehands_dir = Path(__file__).resolve().parents[2]
    coadvisor_config_path = (
        sciencehands_dir
        / "sciencehands"
        / "agents"
        / "config"
        / "coadvisor"
        / "default.yaml"
    )
    coadvisor_config = load_yaml(coadvisor_config_path)
    coadvisor_config["default"]["model"] = llm_model
    coadvisor_config["default"]["condenser_model"] = llm_model

    gh_token = os.getenv("GH_TOKEN", "") or os.getenv("GITHUB_TOKEN", "")
    llm_api_key = os.getenv("LLM_API_KEY", "sk-1234")
    llm_base_url = configured_llm_base_url(os.environ)

    llm = LLM(
        model=llm_model,
        api_key=llm_api_key,
        base_url=llm_base_url,
    )

    tools_to_run = [tool] if tool else list(TOOL_PROMPTS.keys())

    secrets_file = tmp_path / "secrets.env"
    secrets_file.write_text("", encoding="utf-8")
    secrets_file.chmod(0o644)

    mount_dir = f"{sciencehands_dir}/thes_mcp:/workspace/thes_mcp"
    secrets_dir = f"{secrets_file}:/run/secrets/secrets.env:ro"
    system_prompt_dir = (
        f"{sciencehands_dir}/sciencehands/agents/prompts/coadvisor:"
        "/workspace/agents/prompts/coadvisor"
    )
    shared_prompts_dir = (
        f"{sciencehands_dir}/sciencehands/agents/prompts/shared:"
        "/workspace/agents/prompts/shared"
    )
    skills_dir = (
        f"{sciencehands_dir}/sciencehands/skills/coadvisor:/workspace/skills/coadvisor"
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

        for tool_name in tools_to_run:
            prompt = TOOL_PROMPTS[tool_name].replace(DEFAULT_ISSUE_URL, issue_url)
            if query and tool:
                prompt = query

            agent_builder = ScienceHandsAgent(
                role="coadvisor",
                execution_environment="default",
                docker_volume="/workspace",
                agent_config=coadvisor_config,
            )
            agent = agent_builder.create(llm=llm)

            conversation = Conversation(
                agent=agent,
                workspace=workspace,
                secrets={"LLM_API_KEY": llm_api_key, "GH_TOKEN": gh_token},
            )
            try:
                print("=" * 100)
                print(f"Tool under test: {tool_name}")
                print(f"Prompt: {prompt}")
                print("=" * 100)
                conversation.send_message(prompt)
                conversation.run()
            finally:
                conversation.close()

            if tool_name in {
                "async_delegate_tool",
                # "async_waiting_for_input",
            }:
                outbox_listing = workspace.execute_command(
                    "find /workspace/outbox -maxdepth 1 -type f -name 'action_*.json' | sort"
                )
                print(f"Outbox JSON files after {tool_name}: {outbox_listing}")


@pytest.mark.integration
@pytest.mark.docker
@pytest.mark.llm
@pytest.mark.network
@pytest.mark.slow
def test_coadvisor_communication_mcp_smoke(tmp_path: Path) -> None:
    require_live_environment(("GH_TOKEN", "LLM_API_KEY"), executables=("docker",))
    server_image = os.getenv(
        "SCIENCEHANDS_AGENT_SERVER_IMAGE", settings.DEFAULT_AGENT_SERVER_IMAGE
    )
    run_smoke(
        llm_model=os.getenv("LLM_MODEL", "litellm_proxy/gpt-5-mini"),
        repo=DEFAULT_REPO,
        issue_url=DEFAULT_ISSUE_URL,
        tool=None,
        query=None,
        server_image=server_image,
        host_port=None,
        tmp_path=tmp_path,
    )
