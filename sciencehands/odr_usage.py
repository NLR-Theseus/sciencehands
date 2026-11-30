"""Ingest ODR's per-call usage into native OpenHands conversation metrics."""

from __future__ import annotations

import logging
import math
from typing import Any
from uuid import uuid4

from litellm.exceptions import BadRequestError, NotFoundError
from litellm.types.utils import Usage
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.llm import LLM
from openhands.sdk.llm.utils.metrics import Metrics
from openhands.sdk.mcp.definition import MCPToolObservation
from pydantic import BaseModel, Field, StrictInt, ValidationError, model_validator

from litellm import ModelResponse, completion_cost

logger = logging.getLogger(__name__)

ODR_USAGE_PREFIX = "odr:"
_TOKEN_FIELDS = (
    "prompt_tokens",
    "completion_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
    "total_tokens",
)


def is_odr_tool(tool_name: str) -> bool:
    """Match the ODR tool before and after OpenHands server namespacing."""
    return tool_name in {"conduct_deep_research", "odr_conduct_deep_research"}


class ODRTokenUsage(BaseModel):
    """Provider-reported tokens, with cache/reasoning details as subsets."""

    prompt_tokens: StrictInt = Field(ge=0)
    completion_tokens: StrictInt = Field(ge=0)
    cache_read_tokens: StrictInt = Field(ge=0)
    cache_write_tokens: StrictInt = Field(ge=0)
    reasoning_tokens: StrictInt = Field(ge=0)
    total_tokens: StrictInt = Field(ge=0)

    @model_validator(mode="after")
    def validate_counts(self) -> ODRTokenUsage:
        if self.total_tokens != self.prompt_tokens + self.completion_tokens:
            raise ValueError(
                "total_tokens must equal prompt_tokens + completion_tokens"
            )
        if self.cache_read_tokens + self.cache_write_tokens > self.prompt_tokens:
            raise ValueError("cache tokens must be a subset of prompt_tokens")
        if self.reasoning_tokens > self.completion_tokens:
            raise ValueError("reasoning_tokens must be a subset of completion_tokens")
        return self


class ODRUsage(BaseModel):
    """Validate the ODR response without trusting model-generated report text."""

    totals: ODRTokenUsage
    by_model: dict[str, ODRTokenUsage]
    llm_calls: StrictInt = Field(ge=0)
    llm_calls_without_usage: StrictInt = Field(ge=0)

    @model_validator(mode="after")
    def validate_totals(self) -> ODRUsage:
        if self.llm_calls_without_usage > self.llm_calls:
            raise ValueError("llm_calls_without_usage exceeds llm_calls")
        if any(not model.strip() for model in self.by_model):
            raise ValueError("by_model requires non-empty model identifiers")
        for field in _TOKEN_FIELDS:
            if getattr(self.totals, field) != sum(
                getattr(tokens, field) for tokens in self.by_model.values()
            ):
                raise ValueError(f"{field} total does not match by_model")
        return self


class ODRToolObservation(MCPToolObservation):
    """Retain structured accounting in events, not in the model's report text."""

    structured_content: dict[str, Any] = Field(default_factory=dict)
    odr_call_id: str = Field(default_factory=lambda: str(uuid4()))
    accounting_warnings: list[str] = Field(default_factory=list)


def _model_alias(model: str) -> str:
    return model.removeprefix("litellm_proxy/").removeprefix("openai:")


def _price_usage(model: str, tokens: ODRTokenUsage, llm: LLM | None) -> float:
    """Use the same LiteLLM calculator/custom rates as SDK model calls."""
    if not tokens.total_tokens:
        return 0.0
    pricing: dict[str, Any] = {}
    if (
        llm is not None
        and llm.input_cost_per_token is not None
        and llm.output_cost_per_token is not None
    ):
        pricing["custom_cost_per_token"] = {
            "input_cost_per_token": llm.input_cost_per_token,
            "output_cost_per_token": llm.output_cost_per_token,
        }
    cache_read_tokens = tokens.cache_read_tokens if not pricing else 0
    cache_write_tokens = tokens.cache_write_tokens if not pricing else 0
    usage = Usage(
        prompt_tokens=tokens.prompt_tokens,
        completion_tokens=tokens.completion_tokens,
        total_tokens=tokens.total_tokens,
        cache_read_input_tokens=cache_read_tokens,
        cache_creation_input_tokens=cache_write_tokens,
        prompt_tokens_details={
            "cached_tokens": cache_read_tokens,
            "cache_creation_tokens": cache_write_tokens,
        },
        completion_tokens_details={
            "reasoning_tokens": tokens.reasoning_tokens,
            # Older LiteLLM versions require a complete output breakdown.
            "text_tokens": tokens.completion_tokens - tokens.reasoning_tokens,
        },
    )
    cost = float(
        completion_cost(
            completion_response=ModelResponse(model=model, usage=usage),
            model=model,
            **pricing,
        )
    )
    if not math.isfinite(cost) or cost < 0:
        raise ValueError(f"Invalid calculated ODR cost for {model}: {cost}")
    return cost


def _replace_metrics(conversation: LocalConversation, rows: dict[str, Metrics]) -> None:
    stats = conversation.state.stats
    try:
        conversation.state.stats = stats.model_copy(update={"usage_to_metrics": rows})
    finally:
        # Autosave can fail after assignment. Either way, keep the bound SDK
        # callback on the current stats object for later LLM registrations.
        conversation.llm_registry.subscribe(conversation.state.stats.register_llm)


def record_odr_usage(
    conversation: LocalConversation, observation: ODRToolObservation
) -> ODRToolObservation:
    """Persist each tool result once, including usage from failed research."""
    warnings = list(observation.accounting_warnings)
    raw = observation.structured_content.get("usage")
    if raw is None:
        warning = "ODR returned no structured usage; update the ODR submodule"
        logger.warning(warning)
        return observation.model_copy(
            update={"accounting_warnings": [*warnings, warning]}
        )
    try:
        usage = ODRUsage.model_validate(raw)
    except ValidationError as error:
        warning = f"Invalid ODR usage; tokens and cost were not recorded: {error}"
        logger.error(warning)
        return observation.model_copy(
            update={"accounting_warnings": [*warnings, warning]}
        )

    if usage.llm_calls_without_usage:
        warning = (
            f"ODR accounting is incomplete: {usage.llm_calls_without_usage} of "
            f"{usage.llm_calls} model calls had no reported usage"
        )
        logger.warning(warning)
        warnings.append(warning)

    llms = conversation.llm_registry.usage_to_llm
    configured = {_model_alias(llm.model): llm for llm in llms.values()}
    costs: dict[str, float] = {}
    for model, tokens in usage.by_model.items():
        alias = _model_alias(model)
        try:
            costs[model] = _price_usage(alias, tokens, configured.get(alias))
        except (BadRequestError, NotFoundError, ValueError) as error:
            warning = (
                f"ODR cost unavailable for {model}; retaining tokens only: {error}"
            )
            logger.warning(warning)
            warnings.append(warning)

    with conversation.state:
        stats = conversation.state.stats
        rows = dict(stats.usage_to_metrics)
        for model, tokens in usage.by_model.items():
            usage_id = f"{ODR_USAGE_PREFIX}{conversation.id}:{model}"
            previous = rows.get(usage_id)
            if previous is not None and any(
                token_usage.response_id == observation.odr_call_id
                for token_usage in previous.token_usages
            ):
                continue
            metrics = (
                previous.model_copy(deep=True)
                if previous is not None
                else Metrics(model_name=model)
            )
            metrics.add_token_usage(
                prompt_tokens=tokens.prompt_tokens,
                completion_tokens=tokens.completion_tokens,
                cache_read_tokens=tokens.cache_read_tokens,
                cache_write_tokens=tokens.cache_write_tokens,
                reasoning_tokens=tokens.reasoning_tokens,
                context_window=0,
                response_id=observation.odr_call_id,
            )
            if model in costs:
                metrics.add_cost(costs[model])
            rows[usage_id] = metrics
        # Replacing stats (not mutating it) triggers SDK autosave/state updates.
        _replace_metrics(conversation, rows)
    return observation.model_copy(update={"accounting_warnings": warnings})


def sync_delegated_odr_usage(
    parent: LocalConversation, children: list[LocalConversation]
) -> None:
    """Replace cumulative child ODR rows rather than adding them on every turn."""
    rows: dict[str, Metrics] = {}
    for child in children:
        with child.state:
            rows.update(
                {
                    key: metrics.model_copy(deep=True)
                    for key, metrics in child.conversation_stats.usage_to_metrics.items()
                    if key.startswith(ODR_USAGE_PREFIX)
                }
            )
    if rows:
        with parent.state:
            stats = parent.state.stats
            _replace_metrics(parent, {**stats.usage_to_metrics, **rows})
