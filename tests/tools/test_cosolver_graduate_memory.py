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


def test_graduate_memory_writes_identity_memory_file(monkeypatch, tmp_path) -> None:
    from sciencehands.tools import research_tools

    monkeypatch.setenv("SCIENCEHANDS_IDENTITY", "CrystalAgent")
    monkeypatch.setenv("PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr(research_tools.config, "get", lambda key, default=None: default)

    result = asyncio.run(
        mcp_server.graduate_memory(memory_summary="Reusable crystallography notes")
    )

    assert result["success"] is True
    memory_path = tmp_path / ".sciencehands" / "CrystalAgent" / "memory.md"
    assert memory_path.is_file()
    content = memory_path.read_text(encoding="utf-8")
    assert "CrystalAgent" in content
    assert "Reusable crystallography notes" in content