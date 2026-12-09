"""Live smoke test for LiteLLM proxy with OpenHands agent.

Run:
    pytest tests/agents/test_litellm_live.py --run-integration -s
"""

import os
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pytest

from openhands.sdk import LLM, Agent, Conversation, Tool
from openhands.tools.file_editor import FileEditorTool
from openhands.tools.task_tracker import TaskTrackerTool
from openhands.tools.terminal import TerminalTool

pytestmark = [pytest.mark.integration, pytest.mark.network, pytest.mark.llm]


def test_litellm_agent_conversation(tmp_path: Path) -> None:
    """Smoke test that an agent can run a turn through the LiteLLM proxy."""
    base_url = os.environ.get("LLM_BASE_URL", "http://127.0.0.1:4000")
    parsed = urlsplit(base_url)
    if parsed.hostname == "host.docker.internal":
        host = f"127.0.0.1:{parsed.port}" if parsed.port else "127.0.0.1"
        base_url = urlunsplit(parsed._replace(netloc=host))
    llm = LLM(
        model=os.environ.get("LLM_MODEL", "litellm_proxy/gpt-5-mini"),
        api_key=os.environ.get("LLM_API_KEY", "sk-1234"),
        base_url=base_url,
    )

    agent = Agent(
        llm=llm,
        tools=[
            Tool(name=TerminalTool.name),
            Tool(name=FileEditorTool.name),
            Tool(name=TaskTrackerTool.name),
        ],
    )

    conversation = Conversation(agent=agent, workspace=str(tmp_path))
    try:
        conversation.send_message(
            "Write 3 facts about the current project into FACTS.txt."
        )
        conversation.run()
    finally:
        conversation.close()
