from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4
from unittest.mock import Mock

import mcp.types
import pytest
from fastmcp import FastMCP
from openhands.sdk import LLM, Agent
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.event import ObservationEvent
from openhands.sdk.mcp.client import MCPClient
from openhands.sdk.mcp.definition import MCPToolAction, MCPToolObservation
from openhands.sdk.mcp.tool import MCPToolExecutor
from openhands.tools.delegate.definition import DelegateAction
from openhands.tools.delegate.impl import DelegateExecutor
from pydantic import TypeAdapter

from sciencehands.app.base_runner import _log_token_usage
from sciencehands.app.cost_tracker import (
    aggregate_identity_costs,
    update_cost_tracker_comment,
)
from sciencehands.app.data_models import AgentRole, AgentSession
from sciencehands.app.session_manager import SessionManager, SessionRegistry
from sciencehands.odr_usage import (
    ODRTokenUsage,
    ODRToolObservation,
    _price_usage,
    record_odr_usage,
    sync_delegated_odr_usage,
)
from sciencehands.openhands_patches import apply_odr_usage_accounting


@pytest.fixture(autouse=True)
def patch_odr():
    apply_odr_usage_accounting()


def token_usage(prompt=1000, completion=200, cached=300, written=0, reasoning=50):
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "cache_read_tokens": cached,
        "cache_write_tokens": written,
        "reasoning_tokens": reasoning,
        "total_tokens": prompt + completion,
    }


def structured_usage():
    by_model = {
        "gpt-5.4": token_usage(),
        "gpt-5-mini": token_usage(400, 100, 100, 0, 20),
    }
    return {
        "report": "Research report",
        "usage": {
            "by_model": by_model,
            "totals": {
                field: sum(tokens[field] for tokens in by_model.values())
                for field in token_usage()
            },
            "llm_calls": 3,
            "llm_calls_without_usage": 0,
        },
    }


def result(*, error=False, structured=None):
    return mcp.types.CallToolResult(
        content=[
            mcp.types.TextContent(
                type="text",
                text="Research failed" if error else "Research report",
            )
        ],
        structuredContent=structured if structured is not None else structured_usage(),
        isError=error,
    )


class FakeClient:
    def __init__(self, response):
        self.response = response
        self.calls = 0

    def is_connected(self):
        return True

    async def call_tool_mcp(self, **kwargs):
        self.calls += 1
        return self.response

    def call_async_from_sync(self, function, *, action, timeout):
        return asyncio.run(function(action=action))


@pytest.fixture
def conversation(tmp_path):
    llm = LLM(model="litellm_proxy/gpt-5.4", api_key="test-key")
    conv = LocalConversation(
        agent=Agent(llm=llm, tools=[]),
        workspace=tmp_path / "workspace",
        persistence_dir=tmp_path / "conversations",
        visualizer=None,
    )
    conv.llm_registry.subscribe(conv.state.stats.register_llm)
    conv.llm_registry.add(llm)
    return conv


def execute(conversation, response=None):
    client = FakeClient(response or result())
    executor = MCPToolExecutor("conduct_deep_research", client)
    observation = executor(MCPToolAction(data={"query": "test"}), conversation)
    assert client.calls == 1
    return observation


def odr_rows(conversation):
    return {
        key: metrics
        for key, metrics in conversation.conversation_stats.usage_to_metrics.items()
        if key.startswith("odr:")
    }


def test_real_mcp_executor_preserves_report_and_records_per_model(conversation):
    observation = execute(conversation)
    assert isinstance(observation, ODRToolObservation)
    assert observation.content[-1].text == "Research report"
    assert observation.structured_content == structured_usage()
    assert observation.accounting_warnings == []
    assert not observation.is_error
    rows = odr_rows(conversation)
    assert len(rows) == 2
    main = rows[f"odr:{conversation.id}:gpt-5.4"]
    assert main.accumulated_token_usage.prompt_tokens == 1000
    assert main.accumulated_token_usage.completion_tokens == 200
    assert main.accumulated_token_usage.cache_read_tokens == 300
    assert main.accumulated_token_usage.reasoning_tokens == 50
    assert main.accumulated_cost == pytest.approx(0.004825)
    assert main.token_usages[0].response_id == observation.odr_call_id
    assert main.accumulated_token_usage.context_window == 0


def test_usage_is_deduplicated_but_separate_calls_accumulate(conversation):
    observation = execute(conversation)
    before = conversation.conversation_stats.model_dump()
    record_odr_usage(conversation, observation)
    assert conversation.conversation_stats.model_dump() == before
    execute(conversation)
    total = conversation.conversation_stats.get_combined_metrics()
    assert total.accumulated_token_usage.prompt_tokens == 2800
    assert total.accumulated_token_usage.completion_tokens == 600
    assert total.accumulated_cost == pytest.approx(2 * (0.004825 + 0.0002775))


def test_failed_research_still_records_usage(conversation):
    observation = execute(conversation, result(error=True))
    assert observation.is_error
    assert observation.content[-1].text == "Research failed"
    assert (
        conversation.conversation_stats.get_combined_metrics().accumulated_token_usage.prompt_tokens
        == 1400
    )


@pytest.mark.parametrize("error", [False, True])
def test_real_mcp_client_transport_keeps_structured_usage(conversation, error):
    server = FastMCP("odr-test")

    @server._mcp_server.list_tools()
    async def list_tools():
        return [
            mcp.types.Tool(
                name="conduct_deep_research",
                inputSchema={
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                    "required": ["query"],
                },
            )
        ]

    # ODR uses a low-level MCP handler, not FastMCP's return-value serializer.
    @server._mcp_server.call_tool()
    async def call_tool(name, arguments):
        return result(error=error)

    client = MCPClient(server)
    try:
        client.call_async_from_sync(client.connect, timeout=5)
        observation = MCPToolExecutor("conduct_deep_research", client)(
            MCPToolAction(data={"query": "test"}),
            conversation,
        )
    finally:
        client.sync_close()
    assert isinstance(observation, ODRToolObservation)
    assert observation.is_error is error
    assert observation.structured_content == structured_usage()
    assert (
        conversation.conversation_stats.get_combined_metrics().accumulated_token_usage.prompt_tokens
        == 1400
    )


def test_non_odr_tool_is_unchanged(conversation):
    client = FakeClient(result())
    observation = MCPToolExecutor("other_tool", client)(
        MCPToolAction(data={}),
        conversation,
    )
    assert type(observation) is MCPToolObservation
    assert not odr_rows(conversation)


def test_namespaced_odr_tool_is_recognized(conversation):
    observation = MCPToolExecutor("odr_conduct_deep_research", FakeClient(result()))(
        MCPToolAction(data={}),
        conversation,
    )
    assert isinstance(observation, ODRToolObservation)
    assert len(odr_rows(conversation)) == 2


def test_legacy_odr_response_logs_missing_usage(conversation, caplog):
    response = mcp.types.CallToolResult(
        content=[
            mcp.types.TextContent(type="text", text="legacy report"),
        ]
    )
    observation = execute(conversation, response)
    assert observation.content[-1].text == "legacy report"
    assert "no structured usage" in caplog.text
    assert observation.accounting_warnings
    assert not odr_rows(conversation)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda usage: usage["totals"].update(prompt_tokens=-1),
        lambda usage: usage["by_model"]["gpt-5.4"].update(prompt_tokens=True),
        lambda usage: usage["by_model"]["gpt-5.4"].update(prompt_tokens="1000"),
        lambda usage: usage["by_model"]["gpt-5.4"].update(reasoning_tokens=201),
        lambda usage: usage["by_model"]["gpt-5.4"].update(cache_write_tokens=1000),
        lambda usage: usage["by_model"]["gpt-5.4"].update(total_tokens=1),
        lambda usage: usage["totals"].update(prompt_tokens=1500, total_tokens=1800),
        lambda usage: usage.update(llm_calls_without_usage=4),
        lambda usage: usage.pop("by_model"),
    ],
)
def test_invalid_usage_does_not_corrupt_metrics(conversation, caplog, mutate):
    structured = structured_usage()
    mutate(structured["usage"])
    observation = execute(conversation, result(structured=structured))
    assert observation.content[-1].text == "Research report"
    assert observation.accounting_warnings
    assert "Invalid ODR usage" in caplog.text
    assert not odr_rows(conversation)


def test_incomplete_provider_accounting_is_visible(conversation, caplog):
    structured = structured_usage()
    structured["usage"]["llm_calls_without_usage"] = 1
    observation = execute(conversation, result(structured=structured))
    assert "1 of 3" in observation.accounting_warnings[0]
    assert "accounting is incomplete" in caplog.text
    assert len(odr_rows(conversation)) == 2


def test_unknown_pricing_retains_tokens_and_explicit_warning(conversation, caplog):
    structured = structured_usage()
    usage = structured["usage"]
    usage["by_model"]["unpriced-proxy-alias"] = usage["by_model"].pop("gpt-5.4")
    observation = execute(conversation, result(structured=structured))
    assert "cost unavailable" in caplog.text
    assert observation.accounting_warnings
    row = odr_rows(conversation)[f"odr:{conversation.id}:unpriced-proxy-alias"]
    assert row.accumulated_token_usage.prompt_tokens == 1000
    assert not row.costs
    assert row.accumulated_cost == 0


def test_known_custom_rates_are_respected(conversation):
    custom = LLM(
        model="litellm_proxy/custom-alias",
        api_key="test-key",
        usage_id="custom",
        input_cost_per_token=1e-6,
        output_cost_per_token=2e-6,
    )
    conversation.llm_registry.add(custom)
    structured = structured_usage()
    usage = structured["usage"]
    usage["by_model"]["custom-alias"] = usage["by_model"].pop("gpt-5.4")
    observation = execute(conversation, result(structured=structured))
    assert not observation.accounting_warnings
    row = odr_rows(conversation)[f"odr:{conversation.id}:custom-alias"]
    assert row.accumulated_cost == pytest.approx(0.0014)


def test_anthropic_cache_pricing_does_not_double_count():
    tokens = ODRTokenUsage(
        **token_usage(
            prompt=1000,
            completion=200,
            cached=300,
            written=100,
            reasoning=50,
        )
    )
    cost = _price_usage("anthropic/claude-sonnet-4-5-20250929", tokens, None)
    expected = 600 * 3e-6 + 300 * 0.3e-6 + 100 * 3.75e-6 + 200 * 15e-6
    assert cost == pytest.approx(expected)


@pytest.mark.parametrize("reasoning", [0, 50, 200])
def test_pricing_includes_non_reasoning_output_tokens(monkeypatch, reasoning):
    import sciencehands.odr_usage as odr_usage

    calculator = Mock(wraps=odr_usage.completion_cost)
    monkeypatch.setattr(odr_usage, "completion_cost", calculator)
    tokens = ODRTokenUsage(**token_usage(reasoning=reasoning))
    cost = _price_usage("gpt-5-mini", tokens, None)
    priced = calculator.call_args.kwargs["completion_response"].usage
    assert priced.completion_tokens_details.text_tokens == 200 - reasoning
    assert priced.completion_tokens_details.reasoning_tokens == reasoning
    assert cost == pytest.approx(700 * 0.25e-6 + 300 * 0.025e-6 + 200 * 2e-6)


def test_pricing_only_strips_known_transport_prefix(conversation):
    structured = structured_usage()
    usage = structured["usage"]
    usage["by_model"]["litellm_proxy/gpt-5.4"] = usage["by_model"].pop("gpt-5.4")
    observation = execute(conversation, result(structured=structured))
    assert not observation.accounting_warnings
    assert odr_rows(conversation)[
        f"odr:{conversation.id}:litellm_proxy/gpt-5.4"
    ].accumulated_cost == pytest.approx(0.004825)


def test_stats_replacement_keeps_later_llm_registrations(conversation):
    execute(conversation)
    condenser = LLM(model="gpt-5-mini", api_key="test-key", usage_id="condenser")
    conversation.llm_registry.add(condenser)
    condenser.metrics.add_cost(1.0)
    assert "condenser" in conversation.conversation_stats.usage_to_metrics
    assert (
        conversation.conversation_stats.usage_to_metrics["condenser"].accumulated_cost
        == 1.0
    )
    assert len(odr_rows(conversation)) == 2


def test_existing_agent_metrics_keep_updating_after_odr(conversation):
    execute(conversation)
    conversation.agent.llm.metrics.add_cost(1.0)
    combined = conversation.conversation_stats.get_combined_metrics()
    assert combined.accumulated_cost == pytest.approx(1.0 + 0.004825 + 0.0002775)


def test_snapshot_write_failure_preserves_report_and_logs_accounting_error(
    conversation,
    monkeypatch,
    caplog,
):
    def fail_write(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(type(conversation.state), "_save_base_state", fail_write)
    observation = execute(conversation)
    assert observation.content[-1].text == "Research report"
    assert not observation.is_error
    assert "Could not persist ODR accounting" in caplog.text
    assert "disk full" in observation.accounting_warnings[0]
    condenser = LLM(model="gpt-5-mini", api_key="test-key", usage_id="later")
    conversation.llm_registry.add(condenser)
    assert "later" in conversation.conversation_stats.usage_to_metrics


def test_usage_and_observation_survive_persistence_and_resume(conversation):
    observation = execute(conversation)
    event = ObservationEvent(
        observation=observation,
        action_id=str(uuid4()),
        tool_name="odr_conduct_deep_research",
        tool_call_id="call-test",
    )
    restored_event = TypeAdapter(ObservationEvent).validate_json(
        event.model_dump_json()
    )
    assert isinstance(restored_event.observation, ODRToolObservation)
    assert restored_event.observation.structured_content == structured_usage()
    assert restored_event.observation.odr_call_id == observation.odr_call_id
    saved = json.loads(
        (Path(conversation.state.persistence_dir) / "base_state.json").read_text()
    )
    assert any(key.startswith("odr:") for key in saved["stats"]["usage_to_metrics"])
    previous_stats = conversation.conversation_stats.model_dump()
    resumed = LocalConversation(
        agent=conversation.agent,
        workspace=conversation.workspace,
        conversation_id=conversation.id,
        persistence_dir=Path(conversation.state.persistence_dir).parent,
        visualizer=None,
    )
    assert resumed.conversation_stats.model_dump() == previous_stats
    record_odr_usage(resumed, restored_event.observation)
    assert resumed.conversation_stats.model_dump() == previous_stats


def test_concurrent_calls_are_atomic(conversation):
    with ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(lambda _: execute(conversation), range(8)))
    total = conversation.conversation_stats.get_combined_metrics()
    assert total.accumulated_token_usage.prompt_tokens == 8 * 1400
    assert total.accumulated_cost == pytest.approx(8 * (0.004825 + 0.0002775))


def test_child_usage_is_synced_without_double_counting(conversation, tmp_path):
    child = LocalConversation(
        agent=Agent(llm=LLM(model="gpt-5.4", api_key="test-key"), tools=[]),
        workspace=tmp_path / "child",
        visualizer=None,
    )
    execute(child)
    sync_delegated_odr_usage(conversation, [child])
    sync_delegated_odr_usage(conversation, [child])
    assert (
        conversation.conversation_stats.get_combined_metrics().accumulated_token_usage.prompt_tokens
        == 1400
    )
    execute(child)
    sync_delegated_odr_usage(conversation, [child])
    assert (
        conversation.conversation_stats.get_combined_metrics().accumulated_token_usage.prompt_tokens
        == 2800
    )


@pytest.mark.parametrize("fail", [False, True])
def test_real_delegate_executor_rolls_child_usage_into_parent(
    conversation,
    tmp_path,
    monkeypatch,
    fail,
):
    child = LocalConversation(
        agent=Agent(llm=LLM(model="gpt-5.4", api_key="test-key"), tools=[]),
        workspace=tmp_path / "child",
        visualizer=None,
    )

    def run_child():
        execute(child)
        if fail:
            raise RuntimeError("child failed after research")

    monkeypatch.setattr(child, "send_message", lambda *args, **kwargs: None)
    monkeypatch.setattr(child, "run", run_child)
    executor = DelegateExecutor()
    executor._sub_agents["worker"] = child
    for _ in range(2):
        executor(
            DelegateAction(command="delegate", tasks={"worker": "research"}),
            conversation,
        )
    assert (
        conversation.conversation_stats.get_combined_metrics().accumulated_token_usage.prompt_tokens
        == 2800
    )


def test_runner_snapshot_and_discussion_comment_include_odr(conversation, tmp_path):
    conversation.agent.llm.metrics.add_cost(1.0)
    conversation.agent.llm.metrics.add_token_usage(
        prompt_tokens=600,
        completion_tokens=100,
        cache_read_tokens=200,
        cache_write_tokens=0,
        reasoning_tokens=20,
        context_window=0,
        response_id="cosolver-response",
    )
    execute(conversation)
    usage_path = tmp_path / "usage.json"
    for _ in range(2):
        _log_token_usage(conversation, "cosolver", usage_path=usage_path)
    snap = json.loads(usage_path.read_text())
    expected_cost = 1.0 + 0.004825 + 0.0002775
    assert snap["combined"]["cost"] == pytest.approx(expected_cost)
    assert snap["combined"]["prompt_tokens"] == 2000
    assert snap["combined"]["completion_tokens"] == 400
    assert snap["combined"]["reasoning_tokens"] == 90
    assert snap["combined"]["cache_read_tokens"] == 600
    assert len([key for key in snap["per_llm"] if key.startswith("odr:")]) == 2
    registry = SessionRegistry(path=tmp_path / "registry.json")
    registry.sessions["test"] = AgentSession(
        session_id="test",
        role=AgentRole.COSOLVER,
        repo="acme/research",
        identity="LiteratureAgent",
        workspace_dir=str(tmp_path),
    )
    manager = SessionManager(agent_role="coadvisor", registry=registry, max_cosolvers=3)
    totals = aggregate_identity_costs(manager, "acme/research")["LiteratureAgent"]
    assert totals["prompt_tokens"] == 2000
    assert totals["cost"] == pytest.approx(expected_cost)

    gh = Mock(spec=["graphql"])
    gh.graphql.return_value = {
        "updateDiscussionComment": {"comment": {"id": "COMMENT_1"}},
    }
    state = {"cost_tracker_comment_id": "COMMENT_1"}
    for _ in range(2):
        update_cost_tracker_comment(gh, manager, "acme/research", state)
    assert gh.graphql.call_count == 2
    tables = []
    for call in gh.graphql.call_args_list:
        query, variables = call.args
        assert "updateDiscussionComment" in query
        assert variables["id"] == "COMMENT_1"
        table = [
            line for line in variables["body"].splitlines() if line.startswith("|")
        ]
        assert "| LiteratureAgent | $1.0051 | 2,000 | 400 | 600 | 0 | 90 |" in table
        assert (
            "| **Total SH cost** | **$1.0051** | 2,000 | 400 | 600 | 0 | 90 |"
            in table
        )
        tables.append(table)
    assert tables[0] == tables[1]


def test_patch_is_idempotent():
    executor = MCPToolExecutor.__call__
    apply_odr_usage_accounting()
    assert MCPToolExecutor.__call__ is executor
