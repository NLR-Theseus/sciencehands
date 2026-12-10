"""Live LiteLLM routing test for a heterogeneous ScienceHands team.

Run with a LiteLLM proxy exposing ``gpt-5.4`` and ``gpt-5-mini``:

    LLM_API_KEY=sk-1234 LLM_BASE_URL=http://127.0.0.1:4000 \
      .venv/bin/python -m pytest tests/test_heterogeneous_litellm_live.py \
      --run-integration -q
"""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pytest
from pydantic import SecretStr

from openhands.sdk import LLM, Message, TextContent

import sciencehands.agents as agents_module
from sciencehands.agents import ScienceHandsAgent
from sciencehands.common import load_yaml


pytestmark = [pytest.mark.integration, pytest.mark.network, pytest.mark.llm]

COADVISOR_MODEL = os.getenv(
    "SCIENCEHANDS_LIVE_COADVISOR_MODEL",
    os.getenv("LLM_MODEL", "litellm_proxy/gpt-5-mini"),
)
OTHER_AGENT_MODEL = os.getenv(
    "SCIENCEHANDS_LIVE_OTHER_MODEL",
    os.getenv("LLM_MODEL", "litellm_proxy/gpt-5-mini"),
)
CONFIG_ROOT = (
    Path(__file__).resolve().parents[2]
    / "sciencehands"
    / "agents"
    / "config"
)


def _live_template_llm() -> LLM:
    api_key = os.getenv("LLM_API_KEY")
    base_url = os.getenv("LLM_BASE_URL")
    if not api_key or not base_url:
        pytest.skip("LLM_API_KEY and LLM_BASE_URL are required for live LiteLLM test")
    parsed_base_url = urlsplit(base_url)
    if parsed_base_url.hostname == "host.docker.internal":
        host = "127.0.0.1"
        if parsed_base_url.port:
            host = f"{host}:{parsed_base_url.port}"
        base_url = urlunsplit(parsed_base_url._replace(netloc=host))
    return LLM(
        model=OTHER_AGENT_MODEL,
        api_key=SecretStr(api_key),
        base_url=base_url,
        usage_id="live-heterogeneous-test",
        drop_params=True,
        stream=False,
        num_retries=1,
        timeout=60,
        max_output_tokens=128,
        reasoning_effort="low",
    )


def _assert_live_completion(llm: LLM) -> None:
    response = llm.completion(
        [
            Message(
                role="user",
                content=[TextContent(text="Reply with exactly: LIVE_OK")],
            )
        ]
    )
    assert response.message.content
    assert "LIVE_OK" in response.message.content[0].text


def test_live_heterogeneous_team_routes_to_both_litellm_models(monkeypatch):
    if COADVISOR_MODEL == OTHER_AGENT_MODEL:
        pytest.skip(
            "Set distinct SCIENCEHANDS_LIVE_COADVISOR_MODEL and "
            "SCIENCEHANDS_LIVE_OTHER_MODEL to exercise heterogeneous routing"
        )
    template = _live_template_llm()

    coadvisor_config = load_yaml(CONFIG_ROOT / "coadvisor" / "default.yaml")
    coadvisor_config["default_no_docker"]["model"] = COADVISOR_MODEL
    coadvisor_config["default_no_docker"]["condenser_model"] = COADVISOR_MODEL
    
    coadvisor = ScienceHandsAgent(
        role="coadvisor",
        execution_environment="default_no_docker",
        agent_config=coadvisor_config,
        project_root="/workspace",
    ).create(template)

    registered = {}
    monkeypatch.setattr(
        agents_module,
        "register_agent",
        lambda *, name, factory_func, description: registered.update(
            {name: factory_func}
        ),
    )
    monkeypatch.setattr(agents_module, "list_registered_tools", lambda: ["delegate"])

    cosolver_config = load_yaml(CONFIG_ROOT / "cosolver" / "default.yaml")
    cosolver_config["default_no_docker"]["model"] = OTHER_AGENT_MODEL
    cosolver_config["default_no_docker"]["condenser_model"] = OTHER_AGENT_MODEL

    if "cosolver_subagents" not in cosolver_config:
        # create one dummy entry
        cosolver_config["cosolver_subagents"] = [
            {
                "name": "dummy_subagent",
                "description": "dummy",
                "system_prompt": "dummy_prompt.md",
                "model": OTHER_AGENT_MODEL,
                "condenser_model": OTHER_AGENT_MODEL,
            }
        ]
        
    for entry in cosolver_config["cosolver_subagents"]:
        entry["model"] = OTHER_AGENT_MODEL
        entry["condenser_model"] = OTHER_AGENT_MODEL
    cosolver = ScienceHandsAgent(
        role="cosolver",
        execution_environment="default_no_docker",
        agent_config=cosolver_config,
        project_root="/workspace",
    ).create(template)
    worker = next(iter(registered.values()))(
        cosolver.llm.model_copy(update={"stream": False})
    )

    assert coadvisor.llm.model == COADVISOR_MODEL
    assert coadvisor.condenser.llm.model == COADVISOR_MODEL
    assert cosolver.llm.model == OTHER_AGENT_MODEL
    assert cosolver.condenser.llm.model == OTHER_AGENT_MODEL
    assert worker.llm.model == OTHER_AGENT_MODEL
    assert worker.condenser.llm.model == OTHER_AGENT_MODEL

    _assert_live_completion(coadvisor.llm)
    _assert_live_completion(cosolver.llm)
    _assert_live_completion(worker.llm)
