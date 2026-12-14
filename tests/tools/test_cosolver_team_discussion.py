import asyncio
import json
import subprocess

import pytest
from fastmcp import FastMCP

from sciencehands.tools import team_management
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
    ("kwargs", "expected_parent"),
    [
        ({}, None),
        ({"reply_to_comment_id": "DC_parent"}, "DC_parent"),
    ],
)
def test_team_discussion_posts_comment_through_real_handler(
    monkeypatch, tmp_path, kwargs, expected_parent
) -> None:
    repo_dir = tmp_path / "project" / "repo"
    (repo_dir / ".github").mkdir(parents=True)
    subprocess.run(["git", "init", "--quiet", str(repo_dir)], check=True)
    subprocess.run(
        ["git", "-C", str(repo_dir), "remote", "add", "origin", "https://github.com/acme/lab.git"],
        check=True,
    )
    (repo_dir / ".github" / "team-discussion.json").write_text(
        json.dumps({"id": "D_pinned_1"}), encoding="utf-8"
    )

    monkeypatch.setattr(team_management, "_PROJECT_DIR", tmp_path / "project")
    monkeypatch.setattr(team_management, "load_github_token", lambda: "ghs_test_token")
    monkeypatch.setenv("SCIENCEHANDS_IDENTITY", "CrystalAgent")
    monkeypatch.delenv("SCIENCEHANDS_AGENT_ROLE", raising=False)

    graphql_calls = []

    def fake_graphql(query, variables, token):
        graphql_calls.append((query, variables, token))
        return {
            "addDiscussionComment": {
                "comment": {
                    "id": "DC_new",
                    "url": "https://github.com/acme/lab/discussions/1#discussioncomment-1",
                }
            }
        }

    monkeypatch.setattr(team_management, "_graphql", fake_graphql)

    result = asyncio.run(
        mcp_server.post_team_discussion_comment(body="Cross-task findings", **kwargs)
    )

    assert result["success"] is True
    assert "discussions/1#discussioncomment-1" in result["message"]
    assert len(graphql_calls) == 1
    query, variables, token = graphql_calls[0]
    assert token == "ghs_test_token"
    assert variables["id"] == "D_pinned_1"
    assert "Cross-task findings" in variables["body"]
    assert "CrystalAgent" in variables["body"]
    if expected_parent is None:
        assert "parent" not in variables
        assert "replyToId" not in query
    else:
        assert variables["parent"] == expected_parent
        assert "replyToId:$parent" in query
