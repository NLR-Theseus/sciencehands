from __future__ import annotations

from pathlib import Path

import sciencehands.tools.team_management as team_management


def _configure_post(monkeypatch, tmp_path: Path, graphql):
    monkeypatch.setattr(team_management, "load_github_token", lambda: "token")
    monkeypatch.setattr(team_management, "_repo_dir", lambda: tmp_path)
    monkeypatch.setattr(
        team_management, "_repo_slug", lambda _repo_dir: ("owner", "repo")
    )
    monkeypatch.setattr(
        team_management, "_resolve_discussion_id", lambda *_args: "discussion-id"
    )
    monkeypatch.setattr(team_management, "_graphql", graphql)
    monkeypatch.setattr(
        "sciencehands.tools.communication._get_call_cost_footer", lambda: ""
    )


def test_heartbeat_update_creates_anchor_and_replies_to_it(monkeypatch, tmp_path):
    calls = []

    def graphql(query, variables, _token):
        calls.append((query, variables))
        if query.lstrip().startswith("query"):
            return {
                "node": {
                    "comments": {
                        "nodes": [],
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                    }
                }
            }
        if "replyToId" in query:
            return {
                "addDiscussionComment": {
                    "comment": {"id": "update-id", "url": "https://example/update"}
                }
            }
        return {"addDiscussionComment": {"comment": {"id": "anchor-id"}}}

    _configure_post(monkeypatch, tmp_path, graphql)

    result = team_management.post_team_discussion_comment(
        {"body": "Heartbeat update", "heartbeat_update": True}
    )

    assert result["success"] is True
    assert len(calls) == 3
    anchor_query, anchor_variables = calls[1]
    assert "replyToId" not in anchor_query
    assert team_management._HEARTBEAT_ANCHOR_MARKER in anchor_variables["body"]
    _, update_variables = calls[2]
    assert update_variables["parent"] == "anchor-id"
    assert update_variables["body"].startswith("Heartbeat update")


def test_heartbeat_update_reuses_existing_anchor(monkeypatch, tmp_path):
    calls = []

    def graphql(query, variables, _token):
        calls.append((query, variables))
        if query.lstrip().startswith("query"):
            return {
                "node": {
                    "comments": {
                        "nodes": [
                            {
                                "id": "existing-anchor",
                                "body": team_management._HEARTBEAT_ANCHOR_MARKER,
                            }
                        ],
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                    }
                }
            }
        return {
            "addDiscussionComment": {
                "comment": {"id": "update-id", "url": "https://example/update"}
            }
        }

    _configure_post(monkeypatch, tmp_path, graphql)

    result = team_management.post_team_discussion_comment(
        {"body": "Heartbeat update", "heartbeat_update": True}
    )

    assert result["success"] is True
    assert len(calls) == 2
    assert calls[1][1]["parent"] == "existing-anchor"


def test_ordinary_discussion_comment_keeps_requested_parent(monkeypatch, tmp_path):
    calls = []

    def graphql(query, variables, _token):
        calls.append((query, variables))
        return {
            "addDiscussionComment": {
                "comment": {"id": "reply-id", "url": "https://example/reply"}
            }
        }

    _configure_post(monkeypatch, tmp_path, graphql)

    result = team_management.post_team_discussion_comment(
        {"body": "Human-triggered reply", "reply_to_comment_id": "human-comment"}
    )

    assert result["success"] is True
    assert len(calls) == 1
    assert calls[0][1]["parent"] == "human-comment"
