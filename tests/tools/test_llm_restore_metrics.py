from openhands.sdk import Agent, LLM
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.llm.llm_registry import RegistryEvent
from openhands.sdk.llm.utils.metrics import Metrics

from sciencehands.openhands_patches import (
    apply_llm_restore_metrics_telemetry_sync,
)


def test_restore_metrics_rebinds_initialized_telemetry(tmp_path):
    apply_llm_restore_metrics_telemetry_sync()

    llm = LLM(model="litellm_proxy/gpt-5.4", api_key="test-key")
    conversation = LocalConversation(
        agent=Agent(llm=llm, tools=[]),
        workspace=tmp_path / "workspace",
        persistence_dir=tmp_path / "conversations",
        visualizer=None,
    )
    restored_metrics = Metrics(model_name=llm.model)
    restored_metrics.add_cost(1.25)
    conversation.state.stats.usage_to_metrics[llm.usage_id] = restored_metrics

    telemetry = llm.telemetry
    assert telemetry.metrics is not restored_metrics

    conversation.state.stats.register_llm(
        RegistryEvent.model_construct(llm=llm)
    )

    assert llm.metrics is restored_metrics
    assert telemetry.metrics is restored_metrics

    telemetry.metrics.add_cost(0.75)
    telemetry.metrics.add_token_usage(
        prompt_tokens=12,
        completion_tokens=8,
        cache_read_tokens=0,
        cache_write_tokens=0,
        context_window=100,
        response_id="response-1",
    )

    stats_metrics = conversation.state.stats.usage_to_metrics[llm.usage_id]
    assert stats_metrics.accumulated_cost == 2.0
    assert stats_metrics.accumulated_token_usage.prompt_tokens == 12
    assert stats_metrics.accumulated_token_usage.completion_tokens == 8
