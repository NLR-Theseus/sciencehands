from copy import deepcopy
import base64
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock

import pytest

from scripts import rollover_team_discussion as rollover


URL = "https://github.com/OWNER/REPO/discussions/123"


def comment(node_id, body, replies=None):
    return {
        "id": node_id, "body": body, "url": f"{URL}#{node_id}",
        "viewerCanDelete": True, "updatedAt": "2026-01-01",
        "replies": replies or [],
    }


def test_snapshot_paginates_comments_and_replies(monkeypatch):
    def page(nodes, cursor=None):
        return {
            "nodes": nodes,
            "pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor},
        }

    responses = iter([
        {"repository": {"discussion": {"id": "discussion", "number": 123}}},
        {"node": {"comments": page([comment("first", "one")], "comments-page-2")}},
        {"node": {"comments": page([comment("second", "two")])}},
        {"node": {"replies": page([comment("reply-1", "one")], "replies-page-2")}},
        {"node": {"replies": page([comment("reply-2", "two")])}},
        {"node": {"replies": page([])}},
    ])
    api = Mock(side_effect=lambda *a, **kw: next(responses))
    monkeypatch.setattr(rollover, "graphql", api)

    result = rollover.snapshot("OWNER", "REPO", 123)

    assert [c["id"] for c in result["comments"]] == ["first", "second"]
    assert [c["id"] for c in result["comments"][0]["replies"]] == ["reply-1", "reply-2"]
    assert api.call_args_list[2].kwargs == {"id": "discussion", "after": "comments-page-2"}
    assert api.call_args_list[4].kwargs == {"id": "first", "after": "replies-page-2"}


def test_repeated_pagination_cursor_is_rejected(monkeypatch):
    api = Mock(return_value={
        "node": {"replies": {
            "nodes": [],
            "pageInfo": {"hasNextPage": True, "endCursor": "same"},
        }},
    })
    monkeypatch.setattr(rollover, "graphql", api)
    with pytest.raises(RuntimeError, match="pagination cursor"):
        rollover.fetch_connection("id", "replies")
    assert api.call_count == 2


def test_graphql_rejects_partial_data_errors(monkeypatch):
    monkeypatch.setattr(
        rollover.subprocess, "run",
        Mock(return_value=subprocess.CompletedProcess(
            [], 0, stdout=json.dumps({"data": {"node": None}, "errors": ["denied"]}),
        )),
    )
    with pytest.raises(RuntimeError, match="denied"):
        rollover.graphql("query { node { id } }")


@pytest.mark.parametrize("bodies", [
    [rollover.HEARTBEAT_MARKER],
    [rollover.COST_MARKER, rollover.COST_MARKER, rollover.HEARTBEAT_MARKER],
    [rollover.COST_MARKER + rollover.HEARTBEAT_MARKER],
])
def test_find_anchors_rejects_missing_duplicate_or_combined(bodies):
    discussion = {"comments": [comment(str(i), body) for i, body in enumerate(bodies)]}
    with pytest.raises(RuntimeError, match="exactly one"):
        rollover.find_anchors(discussion)


class FakeGitHub:
    def __init__(self):
        self.old = {
            "id": "old", "number": 123, "url": URL, "title": rollover.TITLE,
            "body": "Original plan", "category": {"id": "category"},
            "viewerCanUpdate": True, "isLocked": False,
            "comments": [
                comment("cost", rollover.COST_MARKER + "\ncost"),
                comment("heartbeat", rollover.HEARTBEAT_MARKER, [
                    comment("reply", "history"),
                ]),
                comment("other", "old message"),
            ],
        }
        self.discussions = {"old": self.old}
        self.renderer = {"id": "old", "number": 123, "url": URL, "extra": "keep"}
        self.fail_after_creation = False
        self.fail_after_anchor = False
        self.fail_after_old_rename = False
        self.fail_after_closing_comment = False
        self.fail_after_lock = False
        self.fail_renderer = False
        self.fail_after_renderer = False
        self.rules = []
        self.rulesets = {}

    def repository(self, owner, repo, number):
        discussion = next(d for d in self.discussions.values() if d["number"] == number)
        return {
            "id": "repository", "defaultBranchRef": {"name": "main"},
            "discussion": deepcopy(discussion),
        }

    def titles(self, owner, repo, titles):
        return deepcopy([d for d in self.discussions.values() if d["title"] in titles])

    def create(self, repo_id, category_id, title, body):
        assert repo_id == "repository" and category_id == "category"
        result = {"id": "new", "number": 456, "url": "https://github.com/OWNER/REPO/discussions/456"}
        self.discussions["new"] = {
            **result, "title": title, "body": body, "comments": [],
            "category": {"id": category_id}, "viewerCanUpdate": True,
        }
        if self.fail_after_creation:
            self.fail_after_creation = False
            raise RuntimeError("response lost after creation")
        return result

    def set_title(self, node_id, title):
        self.discussions[node_id]["title"] = title
        if node_id == "old" and self.fail_after_old_rename:
            self.fail_after_old_rename = False
            raise RuntimeError("response lost after old discussion rename")

    def snapshot(self, owner, repo, number):
        return deepcopy(next(d for d in self.discussions.values() if d["number"] == number))

    def fetch(self, node_id, field):
        assert field == "comments"
        return deepcopy(self.discussions[node_id]["comments"])

    def graphql(self, query, **variables):
        node_id = variables["id"]
        if "addDiscussionComment" in query:
            nodes = self.discussions[node_id]["comments"]
            node = comment(f"new-{len(nodes)}", variables["body"])
            nodes.append(node)
            if node_id == "new" and self.fail_after_anchor:
                self.fail_after_anchor = False
                raise RuntimeError("response lost after adding anchor")
            if node_id == "old" and self.fail_after_closing_comment:
                self.fail_after_closing_comment = False
                raise RuntimeError("response lost after adding closing comment")
            return {"addDiscussionComment": {"comment": {"id": node["id"], "body": node["body"]}}}
        if "lockLockable" in query:
            discussion = self.discussions[node_id]
            discussion["isLocked"] = True
            result = {"id": node_id, "isLocked": True}
            if self.fail_after_lock:
                self.fail_after_lock = False
                raise RuntimeError("response lost after locking discussion")
            return {"lockLockable": {"lockedRecord": result}}
        assert "isLocked" in query
        return {"node": {
            "id": node_id,
            "isLocked": self.discussions[node_id]["isLocked"],
        }}

    def renderer_state(self, owner, repo, branch):
        assert branch == "main"
        return deepcopy(self.renderer), "sha"

    def api(self, method, endpoint, payload=None):
        if method == "GET":
            if endpoint.startswith("repos/OWNER/REPO/rules/branches/main?"):
                page = int(endpoint.rsplit("page=", 1)[-1])
                return deepcopy(self.rules[(page - 1) * 100:page * 100])
            if endpoint.startswith("repos/OWNER/REPO/rulesets/"):
                return deepcopy(self.rulesets[int(endpoint.rsplit("/", 1)[-1])])
        assert method == "PUT"
        assert endpoint == "repos/OWNER/REPO/contents/.github/team-discussion.json"
        assert payload["sha"] == "sha" and payload["branch"] == "main"
        if self.fail_renderer:
            self.fail_renderer = False
            raise RuntimeError("branch is protected")
        self.renderer = json.loads(base64.b64decode(payload["content"]))
        if self.fail_after_renderer:
            self.fail_after_renderer = False
            raise RuntimeError("response lost after renderer update")
        return {"commit": {"sha": "commit"}}


@pytest.fixture
def setup(monkeypatch, tmp_path):
    fake = FakeGitHub()
    monkeypatch.setattr(rollover, "repository", fake.repository)
    monkeypatch.setattr(rollover, "find_titles", fake.titles)
    monkeypatch.setattr(rollover, "create_discussion", fake.create)
    monkeypatch.setattr(rollover, "set_title", fake.set_title)
    monkeypatch.setattr(rollover, "renderer_state", fake.renderer_state)
    monkeypatch.setattr(rollover, "api", fake.api)
    monkeypatch.setattr(rollover, "snapshot", fake.snapshot)
    monkeypatch.setattr(rollover, "fetch_connection", fake.fetch)
    monkeypatch.setattr(rollover, "graphql", fake.graphql)
    state_path = tmp_path / "daemon-state.json"
    state_path.write_text(json.dumps({
        "repo": "OWNER/REPO", "daemon_role": "coadvisor",
        "team_discussion_id": "old", "team_discussion_number": 123,
        "cost_tracker_comment_id": "cost",
        "seen": {"discussion_comment_ids": ["other"]},
    }))
    return fake, tmp_path, state_path


def run(setup):
    _, root, state_path = setup
    return rollover.main([URL, "--run-root", str(root), "--state", str(state_path), "--confirm-paused"])


def test_rollover_preserves_history_and_updates_both_states(setup):
    fake, root, state_path = setup
    original = deepcopy(fake.old)
    original_state = json.loads(state_path.read_text())
    assert run(setup) == 0

    backups = list(root.glob("discussion-archive-*.json"))
    assert len(backups) == 1
    assert backups[0].stat().st_mode & 0o777 == 0o600
    assert json.loads(backups[0].read_text())["discussion"] == original
    journal = json.loads((root / "discussion-rollover-OWNER-REPO-123.json").read_text())
    assert journal["complete"] is True
    assert json.loads(Path(journal["state_backup"]).read_text()) == original_state
    assert fake.old["title"] == "Team Roster and Discussion (archived #123)"
    assert fake.old["comments"][:-1] == original["comments"]
    closing_comment = fake.old["comments"][-1]["body"]
    assert "moved" in closing_comment
    assert "[live team discussion](https://github.com/OWNER/REPO/discussions/456)" in closing_comment
    assert fake.old["isLocked"] is True
    new = fake.discussions["new"]
    assert new["title"] == rollover.TITLE
    assert [c["body"] for c in new["comments"]] == [
        original["comments"][0]["body"], original["comments"][1]["body"],
    ]
    assert fake.renderer == {
        "id": "new", "number": 456, "url": new["url"], "extra": "keep",
    }
    state = json.loads(state_path.read_text())
    assert state["team_discussion_id"] == "new"
    assert state["team_discussion_number"] == 456
    assert state["team_discussion_checked_at"] is None
    assert state["cost_tracker_comment_id"] == "new-0"
    assert state["seen"] == original_state["seen"]
    assert run(setup) == 0
    assert len(fake.discussions) == 2
    assert len(new["comments"]) == 2


def test_omitted_state_uses_per_repository_path_under_run_root(monkeypatch, setup):
    fake, root, state_path = setup
    default_state = root / "repos" / "OWNER__REPO" / "daemon-state.json"
    default_state.parent.mkdir(parents=True)
    state_path.rename(default_state)
    monkeypatch.setenv("STATE_PATH", str(root / "different-state.json"))

    assert rollover.main([URL, "--run-root", str(root), "--confirm-paused"]) == 0
    assert json.loads(default_state.read_text())["team_discussion_id"] == "new"
    assert fake.renderer["id"] == "new"


def test_missing_default_state_refuses_rollover(setup, capsys):
    fake, root, _ = setup
    assert rollover.main([URL, "--run-root", str(root), "--confirm-paused"]) == 1
    assert "Use --state" in capsys.readouterr().err
    assert len(fake.discussions) == 1


@pytest.mark.parametrize(
    "failure",
    [
        "creation", "anchor", "renderer", "renderer-response", "old-rename",
        "closing-comment", "lock",
    ],
)
def test_retry_recovers_partial_rollover_without_duplicates(setup, failure):
    fake, _, state_path = setup
    if failure == "creation":
        fake.fail_after_creation = True
    elif failure == "anchor":
        fake.fail_after_anchor = True
    elif failure == "closing-comment":
        fake.fail_after_closing_comment = True
    elif failure == "lock":
        fake.fail_after_lock = True
    elif failure == "renderer-response":
        fake.fail_after_renderer = True
    elif failure == "old-rename":
        fake.fail_after_old_rename = True
    else:
        fake.fail_renderer = True
    assert run(setup) == 1
    expected_id = "new" if failure in ("closing-comment", "lock") else "old"
    assert json.loads(state_path.read_text())["team_discussion_id"] == expected_id
    assert len(fake.discussions) == 2
    assert run(setup) == 0
    assert len(fake.discussions) == 2
    assert len(fake.discussions["new"]["comments"]) == 2
    assert len([
        comment for comment in fake.old["comments"]
        if "sciencehands:rollover-close:" in comment["body"]
    ]) == 1
    assert fake.old["isLocked"] is True
    assert fake.renderer["id"] == json.loads(state_path.read_text())["team_discussion_id"] == "new"


@pytest.mark.parametrize("bypass", ["never", "pull_requests_only", None])
def test_ruleset_without_direct_bypass_blocks_before_github_changes(setup, capsys, bypass):
    fake, _, state_path = setup
    fake.rules = [{"type": "pull_request", "ruleset_id": 42}]
    fake.rulesets = {42: {"name": "Require PRs", "current_user_can_bypass": bypass}}

    assert run(setup) == 1
    assert "Do not re-enable the renderer" in capsys.readouterr().err
    assert list(fake.discussions) == ["old"]
    assert fake.old["title"] == rollover.TITLE
    assert fake.renderer["id"] == json.loads(state_path.read_text())["team_discussion_id"] == "old"


def test_direct_ruleset_bypass_allows_rollover(setup):
    fake, _, _ = setup
    fake.rules = [{"type": "pull_request", "ruleset_id": 42}]
    fake.rulesets = {42: {"name": "Require PRs", "current_user_can_bypass": "always"}}
    assert run(setup) == 0


def test_ruleset_preflight_checks_all_pages_and_fails_closed(setup):
    fake, _, _ = setup
    fake.rules = (
        [{"type": "non_fast_forward", "ruleset_id": 1}] * 100
        + [{"type": "pull_request", "ruleset_id": 42}]
    )
    fake.rulesets = {42: {"current_user_can_bypass": "never"}}
    assert run(setup) == 1
    assert list(fake.discussions) == ["old"]


def test_retry_accepts_renderer_state_merged_by_pr(setup):
    fake, root, _ = setup
    fake.fail_renderer = True
    assert run(setup) == 1
    journal = json.loads((root / "discussion-rollover-OWNER-REPO-123.json").read_text())
    fake.old["title"] = "Team Roster and Discussion (archived #123)"
    fake.discussions["new"]["title"] = rollover.TITLE
    fake.rules = [{"type": "pull_request", "ruleset_id": 42}]
    fake.rulesets = {42: {"current_user_can_bypass": "never"}}
    assert run(setup) == 1
    fake.renderer.update(journal["new"])
    assert run(setup) == 0
    assert fake.old["isLocked"]


def test_renderer_write_failure_does_not_rename_discussions(setup, capsys):
    fake, _, _ = setup
    fake.fail_renderer = True
    assert run(setup) == 1
    assert fake.old["title"] == rollover.TITLE
    assert fake.discussions["new"]["title"].startswith(f"{rollover.TITLE} (rollover ")
    assert fake.renderer["id"] == "old"
    assert "Do not re-enable the renderer" in capsys.readouterr().err
    assert run(setup) == 0


def test_changed_old_discussion_blocks_retry(setup):
    fake, _, state_path = setup
    fake.fail_after_creation = True
    assert run(setup) == 1
    fake.old["comments"].append(comment("new-comment", "unarchived"))
    assert run(setup) == 1
    assert fake.old["title"] == rollover.TITLE
    assert fake.renderer["id"] == json.loads(state_path.read_text())["team_discussion_id"] == "old"


def test_unexpected_renderer_state_fails_before_remote_changes(setup):
    fake, _, _ = setup
    fake.renderer["id"] = "elsewhere"
    assert run(setup) == 1
    assert len(fake.discussions) == 1
    assert fake.old["title"] == rollover.TITLE


def test_failed_backup_prevents_remote_changes(monkeypatch, setup):
    fake, _, _ = setup
    monkeypatch.setattr(rollover, "write_backup", Mock(side_effect=OSError("disk full")))
    assert run(setup) == 1
    assert len(fake.discussions) == 1
    assert fake.old["title"] == rollover.TITLE
    assert fake.renderer["id"] == "old"


def test_other_matching_title_fails_before_creating_replacement(setup):
    fake, _, _ = setup
    fake.discussions["other"] = {
        "id": "other", "number": 999, "title": rollover.TITLE, "body": "other",
    }
    assert run(setup) == 1
    assert "new" not in fake.discussions
    assert fake.old["title"] == rollover.TITLE


def test_paused_confirmation_required(setup):
    _, root, state_path = setup
    with pytest.raises(SystemExit) as exc:
        rollover.main([URL, "--run-root", str(root), "--state", str(state_path)])
    assert exc.value.code == 2


def test_daemon_owner_lock_blocks_rollover(setup):
    fake, _, state_path = setup
    with subprocess.Popen(
        [
            sys.executable, "-c",
            "from pathlib import Path; import sys; "
            "from sciencehands.app.file_state import lock; "
            "ctx = lock(Path(sys.argv[1])); ctx.__enter__(); "
            "print('locked', flush=True); sys.stdin.readline(); ctx.__exit__(None, None, None)",
            str(state_path) + ".owner.lock",
        ],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    ) as process:
        assert process.stdout.readline().strip() == "locked"
        assert run(setup) == 1
        process.stdin.write("\n")
        process.stdin.flush()
        assert process.wait(timeout=10) == 0
    assert len(fake.discussions) == 1
    assert json.loads(state_path.read_text())["team_discussion_id"] == "old"
