"""Runtime patches applied to the installed OpenHands SDK.

Applied in-process at agent-server startup (``agent_server_entry``) and on the
host in ``ScienceHandsAgent.create`` so docker and local conversations behave
identically. Failures raise: an unpatched agent boots fine and then regresses
mid-run, which is far harder to diagnose than a startup error.
"""

from __future__ import annotations

import functools
import logging

from sciencehands.runtime_status import apply_runtime_status

logger = logging.getLogger(__name__)

_APPLIED = False
_ODR_USAGE_APPLIED = False
_LLM_RESTORE_METRICS_APPLIED = False


def apply_odr_usage_accounting() -> None:
    """Preserve ODR usage and add it to persisted native conversation metrics."""
    global _ODR_USAGE_APPLIED
    if _ODR_USAGE_APPLIED:
        return

    from openhands.sdk.mcp.definition import MCPToolObservation
    from openhands.sdk.mcp.tool import MCPToolExecutor
    from openhands.tools.delegate.impl import DelegateExecutor

    from sciencehands.odr_usage import (
        ODRToolObservation,
        is_odr_tool,
        record_odr_usage,
        sync_delegated_odr_usage,
    )

    original_result = MCPToolObservation.from_call_tool_result.__func__
    original_execute = MCPToolExecutor.__call__
    original_delegate = DelegateExecutor.__call__

    @classmethod
    @functools.wraps(original_result)
    def from_call_tool_result(cls, tool_name, result):
        if not is_odr_tool(tool_name):
            return original_result(cls, tool_name, result)
        observation = original_result(ODRToolObservation, tool_name, result)
        return observation.model_copy(update={
            "structured_content": result.structuredContent or {},
        })

    @functools.wraps(original_execute)
    def execute(self, action, conversation=None):
        observation = original_execute(self, action, conversation)
        if isinstance(observation, ODRToolObservation):
            if conversation is None:
                warning = "Cannot record ODR usage without a conversation"
                logger.warning(warning)
                observation = observation.model_copy(update={
                    "accounting_warnings": [*observation.accounting_warnings, warning],
                })
            else:
                try:
                    observation = record_odr_usage(conversation, observation)
                except OSError as error:
                    warning = f"Could not persist ODR accounting: {error}"
                    logger.exception(warning)
                    observation = observation.model_copy(update={
                        "accounting_warnings": [*observation.accounting_warnings, warning],
                    })
        return observation

    @functools.wraps(original_delegate)
    def delegate(self, action, conversation):
        observation = original_delegate(self, action, conversation)
        try:
            sync_delegated_odr_usage(conversation, list(self._sub_agents.values()))
        except OSError:
            logger.exception("Could not persist delegated ODR accounting")
        return observation

    MCPToolObservation.from_call_tool_result = from_call_tool_result
    MCPToolExecutor.__call__ = execute
    DelegateExecutor.__call__ = delegate
    _ODR_USAGE_APPLIED = True


def apply_llm_restore_metrics_telemetry_sync() -> None:
    """Keep LLM telemetry metrics in sync when restoring conversation metrics."""
    global _LLM_RESTORE_METRICS_APPLIED
    if _LLM_RESTORE_METRICS_APPLIED:
        return

    from openhands.sdk import LLM

    original = LLM.restore_metrics

    @functools.wraps(original)
    def restore_metrics(self, metrics):
        original(self, metrics)
        telemetry = getattr(self, "_telemetry", None)
        if telemetry is not None:
            telemetry.metrics = metrics

    LLM.restore_metrics = restore_metrics
    _LLM_RESTORE_METRICS_APPLIED = True


_LLM_CALLBACKS_APPLIED = False


def apply_llm_registry_telemetry_callbacks() -> None:
    """Keep remote telemetry callbacks through the pinned SDK's LLM registration."""
    global _LLM_CALLBACKS_APPLIED
    if _LLM_CALLBACKS_APPLIED:
        return

    from openhands.sdk import LLM
    from openhands.sdk.llm.llm_registry import LLMRegistry

    original = LLMRegistry.add

    @functools.wraps(original)
    def add(self: LLMRegistry, llm: LLM) -> None:
        # RegistryEvent revalidates the LLM, replacing telemetry after the server
        # attached callbacks. Shared-metrics isolation can also reset telemetry.
        telemetry = llm.telemetry
        log_callback = telemetry._log_completions_callback
        stats_callback = telemetry._stats_update_callback
        original(self, llm)
        llm.telemetry.set_log_completions_callback(log_callback)
        llm.telemetry.set_stats_update_callback(stats_callback)

    LLMRegistry.add = add
    _LLM_CALLBACKS_APPLIED = True


def apply_mcp_data_envelope_unwrap() -> None:
    """Tolerate MCP tool calls whose arguments arrive wrapped in a ``data`` key.

    Some models emit ``{"data": {...}}`` instead of flat kwargs, plausibly
    learned from the SDK's own ``MCPToolAction(data=...)`` envelope. The
    generated per-tool schema sets ``extra="forbid"``, so such a call fails
    validation before the tool runs; three of them in one assistant turn trip
    the stuck detector and abort the conversation.

    Only a lone ``data`` key holding a dict is unwrapped, and only for tools
    whose own schema has no ``data`` field. Anything else is left to fail.
    """
    global _APPLIED
    if _APPLIED:
        return

    from openhands.sdk.mcp.tool import MCPToolDefinition, _create_mcp_action_type

    original = MCPToolDefinition.action_from_arguments

    @functools.wraps(original)
    def action_from_arguments(self, arguments):
        if (
            isinstance(arguments, dict)
            and set(arguments) == {"data"}
            and isinstance(arguments["data"], dict)
            and "data" not in _create_mcp_action_type(self.mcp_tool).model_fields
        ):
            logger.warning(
                "Unwrapped stray 'data' envelope in arguments for MCP tool '%s'",
                self.name,
            )
            arguments = arguments["data"]
        return original(self, arguments)

    MCPToolDefinition.action_from_arguments = action_from_arguments
    _APPLIED = True
