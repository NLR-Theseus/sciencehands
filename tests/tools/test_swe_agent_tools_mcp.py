"""Integration smoke test for tools exposed by thes_mcp/swe_agent/mcp_server.py.

Spins up an OpenHands swe-agent and asks it to call each shared MCP tool with
realistic payloads.

Run:
    pytest tests/tools/test_swe_agent_tools_mcp.py --run-integration -s
"""

import os
from pathlib import Path
import subprocess
from urllib.parse import urlsplit, urlunsplit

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
    monkeypatch: pytest.MonkeyPatch,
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
        workspace_root = sciencehands_dir / "tests" / "workspace"
        workspace_root.mkdir(parents=True, exist_ok=True)
        # clone into the empty test repo
        repo_dir = workspace_root / "empty-project-repo"
        if not repo_dir.exists():
            subprocess.run(
                [
                    "git",
                    "clone",
                    "https://github.com/NLR-Theseus/empty-project-repo",
                    str(repo_dir),
                ],
                check=True,
            )
        resolved_project_root = str(repo_dir)
    else:
        resolved_project_root = project_root
    monkeypatch.setenv("PROJECT_ROOT", resolved_project_root)
    print(f"Set PROJECT_ROOT to {resolved_project_root}")

    # ── LLM ──────────────────────────────────────────────────────────────────────
    base_url = os.environ.get("LLM_BASE_URL", "http://127.0.0.1:4000")
    parsed = urlsplit(base_url)
    if parsed.hostname == "host.docker.internal":
        host = f"127.0.0.1:{parsed.port}" if parsed.port else "127.0.0.1"
        base_url = urlunsplit(parsed._replace(netloc=host))
    llm = LLM(
        model=llm_model,
        api_key=os.environ.get("LLM_API_KEY", "sk-1234"),
        base_url=base_url,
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
def test_swe_agent_tools_mcp_smoke(monkeypatch: pytest.MonkeyPatch) -> None:
    run_smoke(
        llm_model=os.getenv("LLM_MODEL", "litellm_proxy/gpt-5-mini"),
        project_root="",
        tool=None,
        query=None,
        profile="default_no_docker",
        monkeypatch=monkeypatch,
        skip_on_missing_env=True,
    )
