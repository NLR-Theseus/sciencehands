"""Live Docker agent -> ODR MCP -> LiteLLM accounting test.

Run from the checkout root after rebuilding the image:

    SCIENCEHANDS_AGENT_SERVER_IMAGE=<image> .venv/bin/python -m pytest \
        tests/tools/test_odr_mcp_live.py --run-integration -s

Requires Docker and a host LiteLLM proxy. Reads LLM_API_KEY and optional
CORPORATE_SSL_PATH from the environment or checkout secrets.env. This incurs
real model usage. Only ODR is enabled; research concurrency and iterations are
bounded, and web search is disabled to keep the accounting probe small.
ODR_MCP_TEST_BASE_URL overrides LLM_BASE_URL (default:
http://host.docker.internal:4000/v1); both accept HTTP(S) gateway-IP URLs.
ODR_MCP_TEST_OUTPUT_DIR retains accounting artifacts (default: pytest tmp_path).
"""

from __future__ import annotations

import json
import math
import os
import shlex
import subprocess
from pathlib import Path

import pytest
import yaml
from dotenv import dotenv_values

from sciencehands import settings
from sciencehands.app.base_runner import _log_token_usage
from sciencehands.odr_usage import ODRToolObservation, ODRUsage, _price_usage
from tests.live_support import (
    ROOT,
    configured_llm_base_url,
    require_live_environment,
    restore_tmp_path_ownership,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.docker,
    pytest.mark.network,
    pytest.mark.llm,
    pytest.mark.slow,
]

ODR_ROOT = "/tmp/sciencehands/thes_mcp/third_party/odr"
TOKEN_FIELDS = (
    "prompt_tokens",
    "completion_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
)
QUERY = (
    "Call the conduct_deep_research tool exactly once with query="
    "'Briefly explain Richardson extrapolation for estimating numerical error. "
    "This is an accounting smoke test: use existing knowledge, do not search "
    "or download papers, and produce a short report.', num_sections=1, "
    "max_researcher_iterations=1, max_react_tool_calls=1, "
    "max_concurrent_research_units=1, max_academic_search_results=1, "
    "max_results_per_source=1. Then finish without calling any more tools."
)


def verify_accounting(conversation, workspace, output: Path) -> None:
    from openhands.sdk.event import ObservationEvent

    observations = [
        event.observation
        for event in conversation.state.events
        if isinstance(event, ObservationEvent)
        and isinstance(event.observation, ODRToolObservation)
    ]
    assert len(observations) == 1, (
        f"Expected exactly one ODR observation, found {len(observations)}"
    )
    observation = observations[0]
    (output / "odr-observation.json").write_text(
        observation.model_dump_json(indent=2), encoding="utf-8",
    )
    assert not observation.is_error, observation.model_dump_json()
    report = observation.structured_content.get("report")
    assert isinstance(report, str) and report.strip(), "ODR returned no report"
    assert "[odr] Research completed but no report" not in report, report
    usage = ODRUsage.model_validate(observation.structured_content["usage"])
    assert usage.llm_calls > 0
    assert usage.llm_calls_without_usage == 0
    assert usage.totals.prompt_tokens > 0
    assert usage.totals.completion_tokens > 0

    snapshot_path = output / "usage.json"
    _log_token_usage(conversation, "odr-live-test", usage_path=snapshot_path)
    snapshot = json.loads(snapshot_path.read_text())
    stats = conversation.conversation_stats
    rows = {
        key: row for key, row in stats.usage_to_metrics.items()
        if key.startswith("odr:")
    }
    expected_ids = {
        f"odr:{conversation.id}:{model}" for model in usage.by_model
    }
    assert set(rows) == expected_ids, (set(rows), expected_ids)
    from litellm.exceptions import BadRequestError, NotFoundError

    unpriced_models: list[str] = []
    for model, tokens in usage.by_model.items():
        key = f"odr:{conversation.id}:{model}"
        row = rows[key]
        assert row.accumulated_token_usage is not None
        for field in TOKEN_FIELDS:
            expected = getattr(tokens, field)
            assert getattr(row.accumulated_token_usage, field) == expected, (key, field)
            assert snapshot["per_llm"][key][field] == expected, (key, field)
        alias = model.removeprefix("litellm_proxy/").removeprefix("openai:")
        try:
            expected_cost = _price_usage(alias, tokens, conversation.agent.llm)
        except (BadRequestError, NotFoundError, ValueError):
            unpriced_models.append(model)
            expected_cost = 0.0
        else:
            assert expected_cost > 0
        assert math.isclose(row.accumulated_cost, expected_cost, rel_tol=1e-9)
        assert math.isclose(
            snapshot["per_llm"][key]["cost"], expected_cost, rel_tol=1e-9,
        )
        assert [item.response_id for item in row.token_usages] == [observation.odr_call_id]

    assert len(observation.accounting_warnings) == len(unpriced_models), (
        observation.accounting_warnings, unpriced_models
    )
    for model in unpriced_models:
        assert any(
            warning.startswith(f"ODR cost unavailable for {model};")
            for warning in observation.accounting_warnings
        ), (model, observation.accounting_warnings)

    for field in (*TOKEN_FIELDS, "cost"):
        expected = sum(row[field] for row in snapshot["per_llm"].values())
        assert math.isclose(snapshot["combined"][field], expected, rel_tol=1e-9), field

    saved_path = f"{conversation.state.persistence_dir}/base_state.json"
    result = workspace.execute_command(f"cat {shlex.quote(saved_path)}")
    assert result.exit_code == 0, result.stderr
    saved_rows = json.loads(result.stdout)["stats"]["usage_to_metrics"]
    (output / "persisted-odr-metrics.json").write_text(
        json.dumps({key: saved_rows[key] for key in rows}, indent=2),
        encoding="utf-8",
    )
    for key, row in rows.items():
        expected = row.model_dump(mode="json", exclude_none=True)
        assert saved_rows[key] == expected, (key, saved_rows[key], expected)

    # Repeated runner polling must not count the same tool result again.
    _log_token_usage(conversation, "odr-live-test", usage_path=snapshot_path)
    repeated = json.loads(snapshot_path.read_text())
    assert repeated["combined"] == snapshot["combined"]
    assert repeated["per_llm"] == snapshot["per_llm"]
    summary = {
        "result": "PASS",
        "conversation_id": str(conversation.id),
        "odr_usage": usage.model_dump(),
        "odr_cost_usd": sum(row.accumulated_cost for row in rows.values()),
        "combined_cost_usd": snapshot["combined"]["cost"],
        "evidence": str(output),
    }
    (output / "result.json").write_text(
        json.dumps(summary, indent=2), encoding="utf-8",
    )
    print(json.dumps(summary, indent=2))


def test_odr_mcp_accounting_in_docker(tmp_path: Path) -> None:
    from openhands.sdk import LLM, Conversation
    from openhands.workspace import DockerWorkspace
    from pydantic import SecretStr

    from sciencehands.agents import ScienceHandsAgent

    require_live_environment((), executables=("docker",))
    image = os.environ.get(
        "SCIENCEHANDS_AGENT_SERVER_IMAGE", settings.DEFAULT_AGENT_SERVER_IMAGE
    )
    secrets = dotenv_values(ROOT / "secrets.env")
    api_key = os.environ.get("LLM_API_KEY") or secrets.get("LLM_API_KEY")
    if not api_key:
        pytest.skip("LLM_API_KEY is required in the environment or checkout secrets.env")
    llm_model = os.environ.get("ODR_MCP_TEST_MODEL") or os.environ.get(
        "LLM_MODEL", "litellm_proxy/gpt-5-mini"
    )
    base_url = configured_llm_base_url(os.environ, override_var="ODR_MCP_TEST_BASE_URL")
    output = Path(os.environ.get("ODR_MCP_TEST_OUTPUT_DIR") or tmp_path).expanduser().resolve()
    output.mkdir(parents=True, exist_ok=True)

    image_info = json.loads(subprocess.check_output(
        ["docker", "image", "inspect", image], text=True,
    ))[0]
    print(f"Testing image {image} ({image_info['Id']})")

    config = yaml.safe_load(
        (ROOT / "sciencehands/agents/config/cosolver/default.yaml").read_text()
    )
    profile = config["default"]
    profile.update(
        model=llm_model, condenser_model=llm_model, openhands_tools=[],
        mcpServers={"odr": config["odr_docker"]},
    )
    config["cosolver_subagents"] = []
    odr_env = {"LANGSMITH_TRACING": "false"}
    volumes = []
    ca_path = os.environ.get("CORPORATE_SSL_PATH") or secrets.get("CORPORATE_SSL_PATH")
    if ca_path:
        certificate = Path(ca_path).expanduser().resolve(strict=True)
        volumes.append(f"{certificate}:/run/odr-corporate-ca.pem:ro")
        odr_env["CORPORATE_SSL_PATH"] = "/run/odr-corporate-ca.pem"
    profile["mcpServers"]["odr"]["env"] = odr_env
    llm = LLM(
        model=llm_model, api_key=SecretStr(api_key), base_url=base_url,
        stream=False, num_retries=1, timeout=120, max_output_tokens=4096,
    )
    builder = ScienceHandsAgent(
        role="cosolver", execution_environment="default", agent_config=config,
        project_root="/workspace", docker_volume="/tmp/sciencehands/sciencehands",
    )
    agent = builder.create(llm)

    odr_config = yaml.safe_load(
        (ROOT / "thes_mcp/third_party/odr/config.yaml").read_text()
    )
    odr_config.update(search_api="none", allow_clarification=False)
    config_path = tmp_path / "odr-config.yaml"
    config_path.write_text(yaml.safe_dump(odr_config), encoding="utf-8")
    config_path.chmod(0o644)
    volumes.append(f"{config_path}:{ODR_ROOT}/config.yaml:ro")

    try:
        with DockerWorkspace(
            server_image=image, working_dir="/workspace",
            platform=f"linux/{image_info['Architecture']}",
            volumes=volumes, forward_env=[], detach_logs=True, read_timeout=1200,
        ) as workspace:
            conversation = Conversation(
                agent=agent, workspace=workspace, visualizer=None,
                max_iteration_per_run=5,
            )
            try:
                conversation.send_message(QUERY)
                conversation.run()
                verify_accounting(conversation, workspace, output)
            finally:
                conversation.close()
    finally:
        restore_tmp_path_ownership(tmp_path, image=image)
