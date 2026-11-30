import asyncio

import pytest
from fastmcp import FastMCP

from thes_mcp.cosolver import mcp_server
from thes_mcp.shared.research_tools import SHARED_TOOLS, parse_ablate, register_tools


def _registered_tools(ablate: set[str]) -> dict:
    mcp = FastMCP("cosolver_team_discussion_test", mask_error_details=False)
    register_tools(mcp, SHARED_TOOLS, ablate=ablate)
    register_tools(mcp, mcp_server.SERVER_TOOLS, ablate=ablate)
    return {tool.name: tool for tool in asyncio.run(mcp._list_tools())}


def test_team_discussion_registration_and_schema() -> None:
    tool = _registered_tools(set())["post_team_discussion_comment"]

    assert tool.parameters["required"] == ["body"]
    assert set(tool.parameters["properties"]) == {
        "body", "reply_to_comment_id"
    }
    assert tool.parameters["properties"]["reply_to_comment_id"]["default"] is None
    assert "cross-task" in tool.description
    assert "Keep routine task progress" in tool.description


def test_team_discussion_can_be_ablated(monkeypatch) -> None:
    monkeypatch.setenv("SCIENCEHANDS_ABLATE_TOOLS", "post_team_discussion_comment")

    full = _registered_tools(set())
    ablated = _registered_tools(parse_ablate(None))

    assert set(ablated) == set(full) - {"post_team_discussion_comment"}


@pytest.mark.parametrize(
    ("kwargs", "reply_to"),
    [
        ({}, None),
        ({"reply_to_comment_id": "DC_parent"}, "DC_parent"),
    ],
)
def test_team_discussion_forwards_to_handler(monkeypatch, kwargs, reply_to) -> None:
    calls = []
    expected = {"success": True, "blocked": False, "message": "Posted comment"}

    async def fake_call(name, **arguments):
        calls.append((name, arguments))
        return expected

    monkeypatch.setattr(mcp_server, "call", fake_call)

    result = asyncio.run(
        mcp_server.post_team_discussion_comment(body="Cross-task findings", **kwargs)
    )

    assert result is expected
    assert calls == [
        (
            "post_team_discussion_comment",
            {
                "body": "Cross-task findings",
                "reply_to_comment_id": reply_to,
            },
        )
    ]
