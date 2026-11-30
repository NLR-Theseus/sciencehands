"""Regression test for models that wrap MCP tool arguments in a `data` envelope.

Such a call fails the generated per-tool schema (`extra="forbid"`) before the
tool runs; three in one assistant turn trip the SDK stuck detector and abort the
conversation.
"""

import mcp.types
from openhands.sdk.mcp.tool import MCPToolDefinition

from sciencehands.openhands_patches import apply_mcp_data_envelope_unwrap

apply_mcp_data_envelope_unwrap()


class _StubTool:
    """Stands in for MCPToolDefinition; action_from_arguments only reads these."""

    def __init__(self, name: str, properties: dict, required: list[str]):
        self.name = name
        self.mcp_tool = mcp.types.Tool(
            name=name,
            description="stub",
            inputSchema={
                "type": "object",
                "properties": properties,
                "required": required,
            },
        )


def _call(stub, arguments):
    return MCPToolDefinition.action_from_arguments(stub, arguments)


def test_data_envelope_is_unwrapped():
    stub = _StubTool(
        "unwrap_delegate_tool",
        {"task_description": {"type": "string"}, "repo": {"type": "string"}},
        ["task_description", "repo"],
    )

    action = _call(stub, {"data": {"task_description": "do it", "repo": "o/r"}})

    assert action.data == {"task_description": "do it", "repo": "o/r"}


def test_tool_with_its_own_data_field_is_not_unwrapped():
    stub = _StubTool("unwrap_data_field_tool", {"data": {"type": "object"}}, ["data"])

    action = _call(stub, {"data": {"task_description": "do it"}})

    assert action.data == {"data": {"task_description": "do it"}}
