"""Transient, per-request budget telemetry for the pinned OpenHands SDK."""

from __future__ import annotations

import functools
import json
import logging
import math
import os
import time
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from weakref import WeakKeyDictionary

from openhands.sdk.agent.agent import Agent
from openhands.sdk.context.condenser.llm_summarizing_condenser import (
    LLMSummarizingCondenser,
)
from openhands.sdk.context.condenser.utils import get_total_token_count
from openhands.sdk.context.view import View
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.conversation.types import (
    ConversationCallbackType,
    ConversationTokenCallbackType,
)
from openhands.sdk.event.condenser import Condensation
from openhands.sdk.llm import LLM, LLMResponse, Message, TextContent
from openhands.sdk.tool import ToolDefinition

logger = logging.getLogger(__name__)
RUNTIME_STATUS_ENV = "SCIENCEHANDS_RUNTIME_STATUS"
BUDGET_PATH_ENV = "SCIENCEHANDS_RUNTIME_BUDGET_PATH"
CONTAINER_BUDGET_DIR = "/run/sciencehands/runtime-status"
BUDGET_FILENAME = "run.json"
COMPRESSION_THRESHOLDS = (0.50, 0.75, 0.95)


def runtime_status_enabled() -> bool:
    value = os.environ.get(RUNTIME_STATUS_ENV, "true").lower().strip()
    if value not in {"0", "false", "no", "off", "1", "true", "yes", "on"}:
        raise ValueError(f"Invalid {RUNTIME_STATUS_ENV}: {value!r}; expected a boolean")
    return value in {"1", "true", "yes", "on"}


@dataclass
class _RunBudget:
    conversation: LocalConversation
    deadline: float | None
    completed_iterations: int = 0


@dataclass
class _CompressionProgress:
    condensation_id: str | None = None
    reported_threshold: float = 0.0


_COMPRESSION_PROGRESS: WeakKeyDictionary[LocalConversation, _CompressionProgress] = (
    WeakKeyDictionary()
)
_RUN_BUDGET: ContextVar[_RunBudget | None] = ContextVar("runtime_run_budget", default=None)
_IN_AGENT_STEP: ContextVar[bool] = ContextVar("runtime_agent_step", default=False)
_APPLIED = False
_BUDGET_READ_RETRY_DELAYS = (0.05, 0.1, 0.2)


def _read_budget_text(path: Path) -> str:
    """Read the bind-mounted budget file, retrying brief ENOENT races on rename."""
    for delay in (*_BUDGET_READ_RETRY_DELAYS, None):
        try:
            return path.read_text()
        except FileNotFoundError:
            if delay is None:
                raise
            time.sleep(delay)
    raise AssertionError("unreachable")


def _read_deadline(conversation: LocalConversation) -> float | None:
    path = os.environ.get(BUDGET_PATH_ENV)
    if not path:
        return None
    try:
        payload = json.loads(_read_budget_text(Path(path)))
        conversation_id = payload["conversation_id"]
        if not isinstance(conversation_id, str) or not conversation_id:
            raise ValueError("conversation_id must be a non-empty string")
        if conversation_id != str(conversation.id):
            return None  # Delegated conversations do not share the parent's run budget.
        deadline = payload["deadline_unix"]
        if deadline is None:
            return math.inf  # JSON null represents an explicitly unlimited wait.
        if (
            isinstance(deadline, bool)
            or not isinstance(deadline, (int, float))
            or not math.isfinite(deadline)
        ):
            raise ValueError("deadline_unix must be a finite number")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        logger.warning("Runtime wait deadline unavailable from %s: %s", path, exc)
        return None
    # Monotonic clocks cannot be compared across host/container processes.
    return time.monotonic() + max(0.0, deadline - time.time())


def _compression_usage(
    conversation: LocalConversation,
) -> tuple[LLMSummarizingCondenser, View, int]:
    agent = conversation.agent
    condenser = agent.condenser
    if not isinstance(condenser, LLMSummarizingCondenser):
        raise TypeError("Runtime status requires an LLMSummarizingCondenser")
    view = View.from_events(conversation.state.events)
    used_tokens = get_total_token_count(view.events, agent.llm)
    return condenser, view, used_tokens


def _status_due(conversation: LocalConversation) -> bool:
    condenser, view, used_tokens = _compression_usage(conversation)
    condensation_id = None
    for event in conversation.state.events:
        if isinstance(event, Condensation):
            condensation_id = event.id
    progress = _COMPRESSION_PROGRESS.setdefault(conversation, _CompressionProgress())
    if progress.condensation_id != condensation_id:
        progress.condensation_id = condensation_id
        progress.reported_threshold = 0.0
    utilization = len(view) / condenser.max_size
    if used_tokens > 0 and condenser.max_tokens is not None:
        utilization = max(utilization, used_tokens / condenser.max_tokens)
    else:
        logger.warning("Runtime compression token headroom unavailable")
    crossed = [
        threshold for threshold in COMPRESSION_THRESHOLDS
        if progress.reported_threshold < threshold <= utilization
    ]
    if not crossed:
        return False
    progress.reported_threshold = crossed[-1]
    return True


def _status_message(budget: _RunBudget) -> Message:
    conversation = budget.conversation
    condenser, view, used_tokens = _compression_usage(conversation)
    tokens = "unavailable"
    if used_tokens > 0 and condenser.max_tokens is not None:
        tokens = str(max(0, condenser.max_tokens - used_tokens))
    else:
        logger.warning("Runtime compression token headroom unavailable")
    if budget.deadline is None:
        remaining_time = "unavailable (no host wait deadline)"
    elif budget.deadline == math.inf:
        remaining_time = "unlimited"
    else:
        remaining_time = f"{max(0.0, budget.deadline - time.monotonic()):.1f} seconds"
    remaining_iterations = max(
        0, conversation.max_iteration_per_run - budget.completed_iterations
    )
    text = (
        "<runtime_status>\n"
        f"Current time: {datetime.now(timezone.utc).isoformat(timespec='seconds')}\n"
        f"Estimated tokens until compression threshold: {tokens}\n"
        f"Events before compression threshold: {max(0, condenser.max_size - len(view))}\n"
        f"Estimated host wait timeout remaining: {remaining_time}\n"
        f"Run iterations remaining, including this step: {remaining_iterations}\n"
        "Compression is eligible when either threshold is exceeded; event-only "
        "compression may be deferred. The host wait timeout is not a server "
        "execution deadline. Iterations reset each run and include compression steps.\n"
        "</runtime_status>"
    )
    return Message(role="user", content=[TextContent(text=text)])


def apply_runtime_status() -> None:
    """Wrap the SDK run/step/completion boundaries without copying its run loop."""
    global _APPLIED
    if _APPLIED:
        return
    from openhands.sdk.agent import agent as agent_module

    original_run = LocalConversation.run
    original_step = agent_module.Agent.step
    original_completion = agent_module.make_llm_completion
    original_prompt_caching = LLM._apply_prompt_caching

    @functools.wraps(original_run)
    def run(self: LocalConversation) -> None:
        if not runtime_status_enabled():
            return original_run(self)
        token = _RUN_BUDGET.set(_RunBudget(self, _read_deadline(self)))
        step_token = _IN_AGENT_STEP.set(False)
        try:
            return original_run(self)
        finally:
            _IN_AGENT_STEP.reset(step_token)
            _RUN_BUDGET.reset(token)

    @functools.wraps(original_step)
    def step(
        self: Agent,
        conversation: LocalConversation,
        on_event: ConversationCallbackType,
        on_token: ConversationTokenCallbackType | None = None,
    ) -> None:
        budget = _RUN_BUDGET.get()
        if budget is None or budget.conversation is not conversation:
            return original_step(self, conversation, on_event, on_token)
        token = _IN_AGENT_STEP.set(True)
        try:
            result = original_step(self, conversation, on_event, on_token)
            budget.completed_iterations += 1
            return result
        finally:
            _IN_AGENT_STEP.reset(token)

    @functools.wraps(original_completion)
    def completion(
        llm: LLM,
        messages: list[Message],
        tools: list[ToolDefinition] | None = None,
        on_token: ConversationTokenCallbackType | None = None,
    ) -> LLMResponse:
        budget = _RUN_BUDGET.get()
        if (
            budget is not None
            and _IN_AGENT_STEP.get()
            and llm is budget.conversation.agent.llm
        ):
            conversation = budget.conversation
            previous = _COMPRESSION_PROGRESS.get(conversation)
            previous = replace(previous) if previous is not None else None
            succeeded = False
            try:
                if _status_due(conversation):
                    budget.deadline = _read_deadline(conversation)
                    messages = [*messages, _status_message(budget)]
                response = original_completion(llm, messages, tools=tools, on_token=on_token)
                succeeded = True
                return response
            finally:
                if not succeeded:
                    if previous is None:
                        _COMPRESSION_PROGRESS.pop(conversation, None)
                    else:
                        _COMPRESSION_PROGRESS[conversation] = previous
        return original_completion(llm, messages, tools=tools, on_token=on_token)

    @functools.wraps(original_prompt_caching)
    def apply_prompt_caching(self: LLM, messages: list[Message]) -> None:
        if messages and any(
            isinstance(content, TextContent)
            and content.text.startswith("<runtime_status>\n")
            for content in messages[-1].content
        ):
            original_prompt_caching(self, messages[:-1])
            messages[-1].content[-1].cache_prompt = False
            return
        original_prompt_caching(self, messages)

    LocalConversation.run = run
    agent_module.Agent.step = step
    agent_module.make_llm_completion = completion
    LLM._apply_prompt_caching = apply_prompt_caching
    _APPLIED = True
