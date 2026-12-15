"""
E2E integration test: conversation persistence mount against a real agent-server.

Unit tests on `_conversation_persistence` can only check the values *our* code
computes (deterministic id, env vars, host dir creation) — they can't catch a
mismatch between our host-side path convention and the agent-server's own
internal convention (e.g. `conversation_id.hex` vs `str(uuid)`), since that
convention lives in the `openhands-agent-server` package, not in this repo.

This test proves the actual contract: start a real agent-server container with
the same volume mount `_conversation_persistence` computes, create a
`Conversation` against it (exactly as `base_runner.run_agent_session` does),
and confirm the server successfully persists conversation state under the
mounted host directory instead of 500ing with FileNotFoundError.

Run:
    export SCIENCEHANDS_AGENT_SERVER_IMAGE=ghcr.io/openhands/agent-server:latest-python
    pytest tests/app/test_conversation_persistence_integration.py --run-integration -s
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def run_test(server_image: str, port: int, ws: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from openhands.sdk import LLM, Agent, Conversation, RemoteConversation
    from sciencehands.app.loopback_workspace import LoopbackDockerWorkspace as DockerWorkspace
    from pydantic import SecretStr

    from sciencehands.agents import ScienceHandsAgent
    from sciencehands.app.base_runner import _conversation_persistence
    from sciencehands.common import detect_platform, load_yaml

    session_key = "sh_cosolver_o__r__issue_persist_e2e"

    for k in ("OH_CONVERSATIONS_PATH", "OH_SECRET_KEY"):
        monkeypatch.setenv(k, "")
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("SCIENCEHANDS_PERSIST_CONVERSATIONS", "1")

    conversation_id, conv_volume = _conversation_persistence(str(ws), session_key)
    assert conversation_id is not None and conv_volume is not None

    config_path = (
        PROJECT_ROOT / "sciencehands" / "agents" / "config" / "cosolver" / "default.yaml"
    )
    agent_config = load_yaml(config_path)

    llm = LLM(
        usage_id="test_conversation_persistence_e2e",
        model=os.getenv("LLM_MODEL", "litellm_proxy/gpt-5-mini"),
        api_key=SecretStr("test-key"),
        drop_params=True,
    )

    print(f"[test] starting DockerWorkspace (image={server_image}, port={port})")
    with DockerWorkspace(
        server_image=server_image,
        host_port=port,
        platform=detect_platform(),
        forward_env=["OH_CONVERSATIONS_PATH", "OH_SECRET_KEY"],
        volumes=[conv_volume],
    ) as workspace:
        agent_builder = ScienceHandsAgent(
            role="cosolver",
            execution_environment="default",
            docker_volume="/workspace",
            project_root="/workspace/project/testrepo",
            agent_config=agent_config,
        )
        agent: Agent = agent_builder.create(llm=llm)

        # This is the exact call base_runner.run_agent_session makes — the
        # regression surface is the server's POST /api/conversations 500ing
        # with FileNotFoundError when the mounted dir isn't pre-created
        # under the id convention the server actually uses.
        print(f"[test] creating conversation (id={conversation_id})")
        conversation = Conversation(
            agent=agent,
            workspace=workspace,
            conversation_id=conversation_id,
            secrets={"LLM_API_KEY": "test-key"},
        )
        assert isinstance(conversation, RemoteConversation)

        try:
            conversation.close()
        except Exception:
            pass

    # The server must have actually written conversation state into OUR
    # mounted host directory — not just avoided raising — proving the
    # mount + id convention line up end to end.
    conv_dir = ws / "agent_conversations" / conversation_id.hex
    contents = list(conv_dir.iterdir()) if conv_dir.is_dir() else []
    print(f"[test] host conversation dir contents: {[p.name for p in contents]}")
    assert contents, f"server did not persist any state under {conv_dir}"


@pytest.mark.integration
@pytest.mark.docker
@pytest.mark.slow
def test_conversation_persistence_mount_e2e(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server_image = os.getenv("SCIENCEHANDS_AGENT_SERVER_IMAGE")
    if not server_image:
        pytest.skip(
            "SCIENCEHANDS_AGENT_SERVER_IMAGE is required for the conversation "
            "persistence mount integration test"
        )
    run_test(
        server_image=server_image,
        port=int(os.getenv("SCIENCEHANDS_E2E_PORT", "8011")),
        ws=tmp_path,
        monkeypatch=monkeypatch,
    )
