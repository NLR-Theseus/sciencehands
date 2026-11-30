from __future__ import annotations
from typing import Any, Dict, Awaitable, Union, Callable, TypeAlias, cast
from fastmcp.exceptions import ToolError
import inspect

HandlerResult: TypeAlias = Dict[str, Any]
HandlerReturn: TypeAlias = Union[HandlerResult, Awaitable[HandlerResult]]


# Allow both sync and async handlers
HANDLERS: Dict[str, Callable[[Dict[str, Any]], HandlerReturn]] = {}


def _load_handlers() -> None:
    if HANDLERS:
        return

    # Lazy imports keep this module import-safe during startup and avoid
    # circular initialization issues when MCP servers import `call`.
    from sciencehands.tools.research_tools import (
        task_intake_handler,
        open_or_update_pull_request_handler,
        graduate_memory_handler,
    )
    from sciencehands.tools.communication import (
        async_delegate_tool,
        post_issue_PR_comment,
        message_coadvisor,
        message_cosolver,
        async_waiting_for_input,
        schedule_next_heartbeat,
        delegate_to_swe_agent,
    )
    from sciencehands.tools.team_management import (
        post_team_discussion_comment,
        submit_team_roster_and_plan_update,
        list_available_roles,
    )

    HANDLERS.update(
        {
            "task_intake": task_intake_handler,
            "open_or_update_pull_request": open_or_update_pull_request_handler,
            "graduate_memory": graduate_memory_handler,
            "async_delegate_tool": async_delegate_tool,
            "post_issue_PR_comment": post_issue_PR_comment,
            "message_coadvisor": message_coadvisor,
            "message_cosolver": message_cosolver,
            "async_waiting_for_input": lambda _args: async_waiting_for_input(),
            "post_team_discussion_comment": post_team_discussion_comment,
            "submit_team_roster_and_plan_update": submit_team_roster_and_plan_update,
            "list_available_roles": list_available_roles,
            "schedule_next_heartbeat": schedule_next_heartbeat,
            "delegate_to_swe_agent": delegate_to_swe_agent,
        }
    )


async def call(name: str, **kwargs) -> HandlerResult:
    _load_handlers()
    handler = HANDLERS.get(name)
    if not handler:
        raise ToolError(f"Unknown tool: {name}")
    args = {k: v for k, v in kwargs.items() if v is not None}
    result = handler(args)
    if inspect.isawaitable(result):
        return await cast(Awaitable[HandlerResult], result)
    return cast(HandlerResult, result)
