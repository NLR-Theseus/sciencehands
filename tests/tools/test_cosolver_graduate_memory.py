import asyncio

from fastmcp import FastMCP

from thes_mcp.cosolver import mcp_server
from thes_mcp.shared.research_tools import register_tools


def _graduate_memory_schema() -> dict:
    mcp = FastMCP("graduate_memory_test", mask_error_details=False)
    register_tools(mcp, {"graduate_memory": mcp_server.graduate_memory})
    tools = asyncio.run(mcp._list_tools())
    tool = next(tool for tool in tools if tool.name == "graduate_memory")
    return tool.parameters


def test_graduate_memory_avoids_reserved_openhands_arguments() -> None:
    schema = _graduate_memory_schema()

    assert schema["required"] == ["memory_summary"]
    assert set(schema["properties"]).isdisjoint({"summary", "security_risk"})


def test_graduate_memory_forwards_summary_to_handler(monkeypatch) -> None:
    calls = []

    async def fake_call(name, **kwargs):
        calls.append((name, kwargs))
        return {"success": True}

    monkeypatch.setattr(mcp_server, "call", fake_call)

    result = asyncio.run(
        mcp_server.graduate_memory(memory_summary="Reusable crystallography notes")
    )

    assert result == {"success": True}
    assert calls == [
        ("graduate_memory", {"summary": "Reusable crystallography notes"})
    ]