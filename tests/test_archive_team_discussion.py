from copy import deepcopy
import json
import subprocess
from unittest.mock import Mock

import pytest

from scripts import archive_team_discussion as archive


URL = "https://github.com/OWNER/REPO/discussions/123"


def comment(node_id, body="ordinary comment", replies=None):
    return {
        "id": node_id,
        "url": f"{URL}#discussioncomment-{node_id}",
        "body": body,
        "updatedAt": "2026-01-01T00:00:00Z",
        "viewerCanDelete": True,
        "replies": replies or [],
    }


@pytest.fixture
def discussion():
    return {
        "id": "discussion",
        "number": 123,
        "body": "Team roster",
        "comments": [
            comment("cost", archive.COST_MARKER),
            comment("heartbeat", archive.HEARTBEAT_MARKER, [comment("heartbeat-reply")]),
            comment("ordinary", replies=[comment("ordinary-reply")]),
        ],
    }


def test_snapshot_paginates_comments_and_replies(monkeypatch):
    def page(nodes, cursor=None):
        return {
            "nodes": nodes,
            "pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor},
        }

    responses = iter([
        {"repository": {"discussion": {"id": "discussion", "number": 123}}},
        {"node": {"comments": page([comment("first")], "comments-page-2")}},
        {"node": {"comments": page([comment("second")])}},
        {"node": {"replies": page([comment("reply-1")], "replies-page-2")}},
        {"node": {"replies": page([comment("reply-2")])}},
        {"node": {"replies": page([])}},
    ])
    api = Mock(side_effect=lambda *a, **kw: next(responses))
    monkeypatch.setattr(archive, "graphql", api)

    result = archive.snapshot("OWNER", "REPO", 123)

    assert [c["id"] for c in result["comments"]] == ["first", "second"]
    assert [c["id"] for c in result["comments"][0]["replies"]] == ["reply-1", "reply-2"]
    assert api.call_args_list[2].kwargs == {"id": "discussion", "after": "comments-page-2"}
    assert api.call_args_list[4].kwargs == {"id": "first", "after": "replies-page-2"}


@pytest.mark.parametrize("delete", [False, True])
def test_main_backs_up_before_deleting_and_preserves_only_anchors(
    monkeypatch, tmp_path, discussion, delete,
):
    remaining = deepcopy(discussion)
    remaining["comments"] = remaining["comments"][:2]
    remaining["comments"][1]["replies"] = []
    snapshots = Mock(side_effect=[discussion, deepcopy(discussion), remaining])
    monkeypatch.setattr(archive, "snapshot", snapshots)
    deleted = []

    def delete_comment(node):
        backups = list(tmp_path.glob("*.json"))
        assert len(backups) == 1
        assert json.loads(backups[0].read_text())["discussion"] == discussion
        deleted.append(node["id"])

    monkeypatch.setattr(archive, "delete_comment", delete_comment)
    args = [URL, "--run-root", str(tmp_path)] + (["--delete"] if delete else [])
    assert archive.main(args) == 0
    backups = list(tmp_path.glob("*.json"))
    assert len(backups) == 1
    assert backups[0].stat().st_mode & 0o777 == 0o600
    assert json.loads(backups[0].read_text())["discussion"] == discussion
    assert deleted == (["heartbeat-reply", "ordinary-reply", "ordinary"] if delete else [])
    assert snapshots.call_count == (3 if delete else 1)


@pytest.mark.parametrize("failure", ["disk", "download", "changed", "permission", "missing", "duplicate"])
def test_failure_prevents_all_deletion(monkeypatch, tmp_path, discussion, failure):
    changed = deepcopy(discussion)
    changed["comments"].append(comment("new"))
    snapshots = Mock(side_effect=[discussion, changed])
    monkeypatch.setattr(archive, "snapshot", snapshots)
    delete = Mock()
    monkeypatch.setattr(archive, "delete_comment", delete)
    if failure == "disk":
        monkeypatch.setattr(archive.os, "fsync", Mock(side_effect=OSError("disk full")))
    elif failure == "download":
        snapshots.side_effect = RuntimeError("reply download failed")
    elif failure == "permission":
        discussion["comments"][-1]["viewerCanDelete"] = False
    elif failure == "missing":
        discussion["comments"][0]["body"] = "not the cost tracker"
    elif failure == "duplicate":
        discussion["comments"].append(comment("duplicate", archive.COST_MARKER))

    assert archive.main([URL, "--run-root", str(tmp_path), "--delete"]) == 1
    delete.assert_not_called()
    if failure in {"missing", "duplicate", "changed", "permission"}:
        assert json.loads(next(tmp_path.glob("*.json")).read_text())["discussion"] == discussion


@pytest.mark.parametrize("change", ["body", "updatedAt", "replies", "permission", "missing"])
def test_delete_refuses_unarchived_changes(monkeypatch, change):
    original = comment("id")
    current = {**original, "replies": {"totalCount": 0}}
    if change == "replies":
        current["replies"]["totalCount"] = 1
    elif change == "permission":
        current["viewerCanDelete"] = False
    elif change == "missing":
        current = None
    else:
        current[change] = "changed"
    api = Mock(return_value={"node": current})
    monkeypatch.setattr(archive, "graphql", api)

    with pytest.raises(RuntimeError, match="Stopping"):
        archive.delete_comment(original)
    assert api.call_count == 1


@pytest.mark.parametrize("confirmation", [None, {"clientMutationId": "id"}])
def test_delete_checks_mutation_confirmation(monkeypatch, confirmation):
    original = comment("id")
    api = Mock(side_effect=[
        {"node": {**original, "replies": {"totalCount": 0}}},
        {"deleteDiscussionComment": confirmation},
    ])
    monkeypatch.setattr(archive, "graphql", api)
    if confirmation is None:
        with pytest.raises(RuntimeError, match="did not confirm"):
            archive.delete_comment(original)
    else:
        archive.delete_comment(original)
    mutation = api.call_args_list[1]
    assert "$id: ID!" in mutation.args[0]
    assert "$clientMutationId: String!" in mutation.args[0]
    assert "id: $id, clientMutationId: $clientMutationId" in mutation.args[0]
    assert mutation.kwargs == {"id": "id", "clientMutationId": "id"}


def test_graphql_rejects_partial_data_errors(monkeypatch):
    monkeypatch.setattr(
        archive.subprocess, "run",
        Mock(return_value=subprocess.CompletedProcess(
            [], 0, stdout=json.dumps({"data": {"node": None}, "errors": ["denied"]}),
        )),
    )
    with pytest.raises(RuntimeError, match="denied"):
        archive.graphql("query { node { id } }")


def test_repeated_pagination_cursor_is_rejected(monkeypatch):
    api = Mock(return_value={
        "node": {"replies": {
            "nodes": [],
            "pageInfo": {"hasNextPage": True, "endCursor": "same"},
        }},
    })
    monkeypatch.setattr(archive, "graphql", api)
    with pytest.raises(RuntimeError, match="pagination cursor"):
        archive.fetch_connection("id", "replies")
    assert api.call_count == 2
