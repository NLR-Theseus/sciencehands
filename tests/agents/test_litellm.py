"""
Integration test for LiteLLM proxy with OpenHands agent.

This script can be run directly for manual testing:
    python tests/test_litellm.py

It should not execute during pytest collection.
"""

import os

import pytest

from openhands.sdk import LLM, Agent, Conversation, Tool
from openhands.tools.file_editor import FileEditorTool
from openhands.tools.task_tracker import TaskTrackerTool
from openhands.tools.terminal import TerminalTool

llm_name = "litellm_proxy/gpt-5.4"
pytestmark = [pytest.mark.integration, pytest.mark.network, pytest.mark.llm]


def test_litellm_agent_conversation():
    """Test that agent can be instantiated and conversation created with LiteLLM proxy."""
    llm = LLM(
        model=llm_name,
        api_key=os.environ.get("LLM_API_KEY", "sk-1234"),
        base_url="http://0.0.0.0:4000",
    )

    agent = Agent(
        llm=llm,
        tools=[
            Tool(name=TerminalTool.name),
            Tool(name=FileEditorTool.name),
            Tool(name=TaskTrackerTool.name),
        ],
    )

    cwd = os.getcwd()
    conversation = Conversation(agent=agent, workspace=cwd)

    # Verify objects are instantiated correctly
    assert conversation is not None
    assert agent is not None
    assert llm is not None


def main():
    """Run the interactive agent session (for manual testing only)."""
    llm = LLM(
        model=llm_name,
        api_key=os.environ.get("LLM_API_KEY", "sk-1234"),
        base_url="http://0.0.0.0:4000",
    )

    agent = Agent(
        llm=llm,
        tools=[
            Tool(name=TerminalTool.name),
            Tool(name=FileEditorTool.name),
            Tool(name=TaskTrackerTool.name),
        ],
    )

    cwd = os.getcwd()
    conversation = Conversation(agent=agent, workspace=cwd)

    conversation.send_message("Write 3 facts about the current project into FACTS.txt.")
    conversation.run()
    print("All done!")


if __name__ == "__main__":
    main()
