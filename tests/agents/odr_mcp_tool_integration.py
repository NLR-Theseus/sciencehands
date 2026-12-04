"""Live Docker agent -> ODR MCP -> LiteLLM accounting test.

Run from the checkout root after rebuilding the image:
    SCIENCEHANDS_AGENT_SERVER_IMAGE=<image> .venv/bin/python \
        tests/agents/odr_mcp_tool_integration.py

Requires Docker and a host LiteLLM proxy. Reads LLM_API_KEY and optional
CORPORATE_SSL_PATH from the environment or checkout secrets.env. This incurs
real model usage. Only ODR is enabled; research concurrency and iterations are
bounded, and web search is disabled to keep the accounting probe small.
--base-url overrides LLM_BASE_URL; both accept HTTP(S) gateway-IP URLs.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import shlex
import subprocess
from datetime import datetime
from collections.abc import Mapping
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import yaml
from dotenv import dotenv_values
from openhands.sdk import LLM, Conversation
from openhands.sdk.event import ObservationEvent
from openhands.workspace import DockerWorkspace
from pydantic import SecretStr

from sciencehands.agents import ScienceHandsAgent
from sciencehands.app.base_runner import _log_token_usage
from sciencehands.odr_usage import ODRToolObservation, ODRUsage, _price_usage

ROOT = Path(__file__).resolve().parents[2]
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


def verify_accounting(conversation, workspace: DockerWorkspace, output: Path) -> None:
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
    assert not observation.accounting_warnings, observation.accounting_warnings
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
    for model, tokens in usage.by_model.items():
        key = f"odr:{conversation.id}:{model}"
        row = rows[key]
        assert row.accumulated_token_usage is not None
        for field in TOKEN_FIELDS:
            expected = getattr(tokens, field)
            assert getattr(row.accumulated_token_usage, field) == expected, (key, field)
            assert snapshot["per_llm"][key][field] == expected, (key, field)
        alias = model.removeprefix("litellm_proxy/").removeprefix("openai:")
        expected_cost = _price_usage(alias, tokens, conversation.agent.llm)
        assert expected_cost > 0
        assert math.isclose(row.accumulated_cost, expected_cost, rel_tol=1e-9)
        assert math.isclose(
            snapshot["per_llm"][key]["cost"], expected_cost, rel_tol=1e-9,
        )
        assert [item.response_id for item in row.token_usages] == [observation.odr_call_id]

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


def _llm_base_url(value: str) -> str:
    try:
        parsed = urlsplit(value)
        valid = parsed.scheme in {"http", "https"} and parsed.hostname and (
            parsed.port is None or parsed.port > 0
        )
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Invalid LiteLLM URL: {exc}") from exc
    if not valid:
        raise argparse.ArgumentTypeError("LiteLLM URL must be an absolute HTTP(S) URL")
    return value.rstrip("/")


def _parse_args(
    parser: argparse.ArgumentParser,
    argv: list[str] | None = None,
    environ: Mapping[str, str] | None = None,
) -> argparse.Namespace:
    environ = os.environ if environ is None else environ
    parser.add_argument("--agent-role", choices=["cosolver"], default="cosolver")
    parser.add_argument("--llm", default="litellm_proxy/gpt-5-mini")
    parser.add_argument(
        "--image", default=environ.get("SCIENCEHANDS_AGENT_SERVER_IMAGE"),
    )
    parser.add_argument(
        "--base-url",
        default=environ.get("LLM_BASE_URL", "http://host.docker.internal:4000/v1"),
        type=_llm_base_url,
        help="LiteLLM URL reachable from inside Docker.",
    )
    parser.add_argument(
        "--project-root", type=Path,
        default=ROOT / "logs" / f"odr-live-{datetime.now():%Y%m%d_%H%M%S}",
        help="Host directory for accounting evidence.",
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if not args.image:
        parser.error("Set --image or SCIENCEHANDS_AGENT_SERVER_IMAGE to the rebuilt image")
    return args


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    args = _parse_args(parser)
    secrets = dotenv_values(ROOT / "secrets.env")
    api_key = os.environ.get("LLM_API_KEY") or secrets.get("LLM_API_KEY")
    if not api_key:
        parser.error("LLM_API_KEY is required in the environment or checkout secrets.env")
    output = args.project_root.expanduser().resolve()
    output.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        handlers=[
            logging.FileHandler(output / "test.log"),
            logging.StreamHandler(),
        ],
    )
    image_info = json.loads(subprocess.check_output(
        ["docker", "image", "inspect", args.image], text=True,
    ))[0]
    print(f"Testing image {args.image} ({image_info['Id']})")
    config = yaml.safe_load(
        (ROOT / "sciencehands/agents/config/cosolver/default.yaml").read_text()
    )
    profile = config["default"]
    profile.update(
        model=args.llm, condenser_model=args.llm, openhands_tools=[],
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
        model=args.llm, api_key=SecretStr(api_key), base_url=args.base_url,
        stream=False, num_retries=1, timeout=120, max_output_tokens=4096,
    )
    builder = ScienceHandsAgent(
        role=args.agent_role, execution_environment="default", agent_config=config,
        project_root="/workspace", docker_volume="/tmp/sciencehands/sciencehands",
    )
    agent = builder.create(llm)
    with TemporaryDirectory(prefix="odr-live-") as scratch:
        odr_config = yaml.safe_load(
            (ROOT / "thes_mcp/third_party/odr/config.yaml").read_text()
        )
        odr_config.update(search_api="none", allow_clarification=False)
        config_path = Path(scratch) / "config.yaml"
        config_path.write_text(yaml.safe_dump(odr_config), encoding="utf-8")
        config_path.chmod(0o644)
        volumes.append(f"{config_path}:{ODR_ROOT}/config.yaml:ro")
        with DockerWorkspace(
            server_image=args.image, working_dir="/workspace",
            platform=f"linux/{image_info['Architecture']}",
            volumes=volumes, forward_env=[], detach_logs=True, read_timeout=1200,
        ) as workspace:
            conversation = Conversation(
                agent=agent, workspace=workspace, visualizer=None,
                max_iteration_per_run=5,
            )
            try:
                if args.dry_run:
                    print("Dry run: Docker conversation created; no LLM calls made.")
                    return
                conversation.send_message(QUERY)
                conversation.run()
                verify_accounting(conversation, workspace, output)
            finally:
                conversation.close()


if __name__ == "__main__":
    main()
