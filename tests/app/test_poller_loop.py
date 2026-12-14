#!/usr/bin/env python3
"""
Unit Test: Poller loop logic in app.py.

Tests the poll functions and dispatch logic using mocked GitHub API responses,
without requiring a real GH_TOKEN, tmux, or Docker. Each sub-test covers one
slice of the daemon loop:

  1. poll_new_issues_created_with_label  — detects labeled issues, skips seen ones
  2. poll_new_prs_created_with_label     — detects labeled PRs, skips seen ones
  3. poll_issue_and_pr_issue_comments    — triggers on mention and on label+comment
  4. poll_pr_review_comments             — triggers on mention in PR review comment
  5. poll_sciencehands_git_tags          — detects matching new git tags
  6. dispatch_triggers (dry_run)         — routes triggers, prints intent, no tmux
  7. Full poll cycle                     — one complete daemon loop iteration:
                                           poll → state update → dispatch → outbox scan

Run:
    pytest tests/app/test_poller_loop.py
    pytest tests/app/test_poller_loop.py -v
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict
from unittest.mock import MagicMock, patch, call

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]

from sciencehands.app.app import (
    GitHubClient,
    _prime_discussion_comments,
    contains_mention,
    dispatch_triggers,
    issue_has_sciencehands_label,
    label_matches_sciencehands,
    load_state,
    parse_iso,
    poll_issue_and_pr_issue_comments,
    poll_new_issues_created_with_label,
    poll_new_prs_created_with_label,
    poll_pr_review_comments,
    poll_sciencehands_git_tags,
    poll_team_discussion_comments,
    save_state,
)
from sciencehands.app.data_models import AgentRole, Trigger

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

REPO = "test-owner/test-repo"
TAG = "sciencehands"
MENTION = "@sciencehands"
SELF_LOGIN = "sciencehands-bot"


def _fresh_state() -> Dict[str, Any]:
    return {
        "version": 2,
        "watermarks": {
            "issues_created_after": None,
            "prs_created_after": None,
            "issue_comments_after": None,
            "review_comments_after": None,
            "tags_checked_at": None,
        },
        "seen": {
            "issue_ids": [],
            "pr_ids": [],
            "comment_ids": [],
            "review_comment_ids": [],
            "tag_refs": [],
        },
        "meta": {},
    }


def _mock_gh(api_base: str = "https://api.github.com") -> MagicMock:
    gh = MagicMock(spec=GitHubClient)
    gh.api_base = api_base
    return gh


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_poll_issues_detects_labeled_issue() -> None:
    """poll_new_issues_created_with_label returns a trigger for a labeled issue."""
    gh = _mock_gh()
    state = _fresh_state()

    gh.get.return_value = [
        {
            "id": 1001,
            "number": 5,
            "title": "Run analysis",
            "body": "@ScienceHands Please run the pipeline.",
            "html_url": f"https://github.com/{REPO}/issues/5",
            "created_at": "2026-03-30T10:00:00Z",
            "labels": [{"name": "sciencehands"}],
            "user": {"login": "alice"},
        }
    ]

    triggers = poll_new_issues_created_with_label(gh, REPO, TAG, MENTION, state)

    assert len(triggers) == 1
    t = triggers[0]
    assert t.kind == "issue_created"
    assert t.number == 5
    assert 1001 in state["seen"]["issue_ids"]
    assert state["watermarks"]["issues_created_after"] == "2026-03-30T10:00:00Z"


def test_poll_issues_skips_already_seen() -> None:
    """poll_new_issues_created_with_label skips issues already in seen set."""
    gh = _mock_gh()
    state = _fresh_state()
    state["seen"]["issue_ids"] = [1001]

    gh.get.return_value = [
        {
            "id": 1001,
            "number": 5,
            "title": "Run analysis",
            "body": "body",
            "html_url": f"https://github.com/{REPO}/issues/5",
            "created_at": "2026-03-30T10:00:00Z",
            "labels": [{"name": "sciencehands"}],
            "user": {"login": "alice"},
        }
    ]

    triggers = poll_new_issues_created_with_label(gh, REPO, TAG, MENTION, state)
    assert len(triggers) == 0


def test_poll_issues_skips_prs() -> None:
    """poll_new_issues_created_with_label ignores items with pull_request key."""
    gh = _mock_gh()
    state = _fresh_state()

    gh.get.return_value = [
        {
            "id": 2001,
            "number": 3,
            "title": "My PR",
            "body": "body",
            "html_url": f"https://github.com/{REPO}/pull/3",
            "created_at": "2026-03-30T10:00:00Z",
            "labels": [{"name": "sciencehands"}],
            "pull_request": {"url": "..."},
            "user": {"login": "bob"},
        }
    ]

    triggers = poll_new_issues_created_with_label(gh, REPO, TAG, MENTION, state)
    assert len(triggers) == 0


def test_poll_prs_detects_labeled_pr() -> None:
    """poll_new_prs_created_with_label returns a trigger for a labeled PR."""
    gh = _mock_gh()
    state = _fresh_state()

    pr_obj = {
        "id": 3001,
        "number": 7,
        "title": "Add feature",
        "body": "Implement X",
        "html_url": f"https://github.com/{REPO}/pull/7",
        "created_at": "2026-03-30T11:00:00Z",
        "user": {"login": "carol"},
    }
    issue_obj = {
        "number": 7,
        "html_url": f"https://github.com/{REPO}/pull/7",
        "title": "Add feature",
        "labels": [{"name": "sciencehands"}],
        "pull_request": {},
    }

    def _gh_get(path, params=None):
        if path.endswith("/pulls"):
            return [pr_obj]
        return issue_obj

    gh.get.side_effect = _gh_get

    triggers = poll_new_prs_created_with_label(gh, REPO, TAG, state)
    assert len(triggers) == 1
    assert triggers[0].kind == "pr_created"
    assert 3001 in state["seen"]["pr_ids"]


def test_poll_comments_triggers_on_mention() -> None:
    """poll_issue_and_pr_issue_comments triggers on @mention in comment body."""
    gh = _mock_gh()
    state = _fresh_state()

    comment = {
        "id": 5001,
        "created_at": "2026-03-30T12:00:00Z",
        "body": f"Hey {MENTION} please analyze this",
        "user": {"login": "dave"},
        "author_association": "COLLABORATOR",
        "issue_url": f"https://api.github.com/repos/{REPO}/issues/10",
    }
    issue_obj = {
        "number": 10,
        "title": "Some issue",
        "html_url": f"https://github.com/{REPO}/issues/10",
        "labels": [],
    }

    def _gh_get(path, params=None):
        if "issues/comments" in path:
            return [comment]
        return issue_obj

    gh.get.side_effect = _gh_get

    triggers = poll_issue_and_pr_issue_comments(
        gh, REPO, TAG, MENTION, SELF_LOGIN, state
    )
    assert len(triggers) == 1
    assert triggers[0].kind == "mention_comment"
    assert triggers[0].key == "5001"
    assert triggers[0].author_association == "COLLABORATOR"


def test_poll_comments_triggers_on_labeled_issue() -> None:
    """poll_issue_and_pr_issue_comments triggers when parent issue is labeled."""
    gh = _mock_gh()
    state = _fresh_state()

    comment = {
        "id": 5002,
        "created_at": "2026-03-30T12:05:00Z",
        "body": "Some follow-up comment with no mention",
        "user": {"login": "eve"},
        "issue_url": f"https://api.github.com/repos/{REPO}/issues/11",
    }
    issue_obj = {
        "number": 11,
        "title": "Labeled issue",
        "html_url": f"https://github.com/{REPO}/issues/11",
        "labels": [{"name": "sciencehands"}],
    }

    def _gh_get(path, params=None):
        if "issues/comments" in path:
            return [comment]
        return issue_obj

    gh.get.side_effect = _gh_get

    triggers = poll_issue_and_pr_issue_comments(
        gh, REPO, TAG, MENTION, SELF_LOGIN, state
    )
    assert len(triggers) == 1
    assert triggers[0].kind == "issue_comment"


def test_poll_comments_skips_self() -> None:
    """poll_issue_and_pr_issue_comments skips comments from self_login."""
    gh = _mock_gh()
    state = _fresh_state()

    comment = {
        "id": 5003,
        "created_at": "2026-03-30T12:10:00Z",
        "body": f"{MENTION} doing something",
        "user": {"login": SELF_LOGIN},
        "issue_url": f"https://api.github.com/repos/{REPO}/issues/12",
    }

    gh.get.side_effect = lambda path, params=None: (
        [comment]
        if "issues/comments" in path
        else {"number": 12, "title": "", "html_url": "", "labels": []}
    )

    triggers = poll_issue_and_pr_issue_comments(
        gh, REPO, TAG, MENTION, SELF_LOGIN, state
    )
    assert len(triggers) == 0
    assert 5003 in state["seen"]["comment_ids"]


def test_poll_review_comments_triggers_on_mention() -> None:
    """poll_pr_review_comments triggers on @mention in inline review comment."""
    gh = _mock_gh()
    state = _fresh_state()

    review_comment = {
        "id": 7001,
        "created_at": "2026-03-30T13:00:00Z",
        "body": f"{MENTION} can you fix this?",
        "user": {"login": "frank"},
        "pull_request_url": f"https://api.github.com/repos/{REPO}/pulls/20",
    }
    pr_obj = {
        "number": 20,
        "title": "Big PR",
        "html_url": f"https://github.com/{REPO}/pull/20",
    }
    issue_obj = {
        "number": 20,
        "labels": [],
    }

    def _gh_get(path, params=None):
        if "pulls/comments" in path:
            return [review_comment]
        if path.endswith("/pulls/20"):
            return pr_obj
        return issue_obj

    gh.get.side_effect = _gh_get

    triggers = poll_pr_review_comments(gh, REPO, TAG, MENTION, SELF_LOGIN, state)
    assert len(triggers) == 1
    assert triggers[0].kind == "mention_comment"


def test_poll_tags_detects_new_tag() -> None:
    """poll_sciencehands_git_tags returns a trigger for a new matching tag."""
    gh = _mock_gh()
    state = _fresh_state()

    gh.get.return_value = [
        {"name": "sciencehands-v1.0", "commit": {"sha": "abc1234567890"}},
        {"name": "v2.0"},  # should not match
    ]

    triggers = poll_sciencehands_git_tags(gh, REPO, TAG, state)
    assert len(triggers) == 1
    assert triggers[0].kind == "tag_created"
    assert "refs/tags/sciencehands-v1.0" in state["seen"]["tag_refs"]
    assert "refs/tags/v2.0" not in state["seen"]["tag_refs"]


def test_poll_tags_skips_seen() -> None:
    """poll_sciencehands_git_tags skips tags already in seen set."""
    gh = _mock_gh()
    state = _fresh_state()
    state["seen"]["tag_refs"] = ["refs/tags/sciencehands-v1.0"]

    gh.get.return_value = [
        {"name": "sciencehands-v1.0", "commit": {"sha": "abc1234"}},
    ]

    triggers = poll_sciencehands_git_tags(gh, REPO, TAG, state)
    assert len(triggers) == 0


def test_dispatch_triggers_dry_run(tmp_path: Path) -> None:
    """dispatch_triggers with dry_run=True prints intent without starting sessions."""
    from sciencehands.app.session_manager import SessionManager, SessionRegistry

    registry_path = tmp_path / "registry.json"
    registry = SessionRegistry(path=registry_path)
    session_mgr = SessionManager(
        agent_role=AgentRole.COADVISOR.value,
        registry=registry,
        max_cosolvers=2,
    )

    trigger = Trigger(
        kind="mention_comment",
        url=f"https://github.com/{REPO}/issues/5",
        title="Issue #5",
        body=f"{MENTION} please help",
        actor="alice",
        key="comment_9001",
        repo=REPO,
        number=5,
    )

    dispatch_triggers(
        triggers=[trigger],
        session_mgr=session_mgr,
        runner_script_path=str(tmp_path / "runner.py"),
        dry_run=True,
        agent_role_config="default.yaml",
        execution_environment="default",
    )
    assert len(session_mgr.registry.sessions) == 0


def test_dispatch_triggers_deduplicates_by_key(tmp_path: Path) -> None:
    """dispatch_triggers drops duplicate trigger keys before routing."""
    from sciencehands.app.session_manager import SessionManager, SessionRegistry

    registry = SessionRegistry(path=tmp_path / "registry.json")
    session_mgr = SessionManager(
        agent_role=AgentRole.COADVISOR.value,
        registry=registry,
        max_cosolvers=2,
    )

    trigger1 = Trigger(
        kind="mention_comment",
        url=f"https://github.com/{REPO}/issues/5",
        title="Issue #5",
        body=f"{MENTION} please help",
        actor="alice",
        key="comment_9002",
        repo=REPO,
        number=5,
    )
    trigger2 = Trigger(
        kind="issue_comment",
        url=f"https://github.com/{REPO}/issues/5#issuecomment-9002",
        title="Issue #5 follow-up",
        body="same event repeated",
        actor="bob",
        key="comment_9002",
        repo=REPO,
        number=5,
    )

    session_mgr.route_trigger = MagicMock(
        return_value=MagicMock(rejected_reason=None, targets=[])
    )

    dispatch_triggers(
        triggers=[trigger1, trigger2],
        session_mgr=session_mgr,
        runner_script_path=str(tmp_path / "runner.py"),
        dry_run=True,
        agent_role_config="default.yaml",
        execution_environment="default",
    )

    assert session_mgr.route_trigger.call_count == 1
    assert session_mgr.route_trigger.call_args.args[0] == trigger1


def test_state_persistence(tmp_path: Path) -> None:
    """save_state and load_state round-trip correctly."""
    state_path = tmp_path / "state.json"
    original = _fresh_state()
    original["watermarks"]["issues_created_after"] = "2026-03-30T10:00:00Z"
    original["seen"]["issue_ids"] = [1001, 1002]

    save_state(state_path, original)

    assert state_path.exists()
    loaded = load_state(state_path)
    assert loaded["watermarks"]["issues_created_after"] == "2026-03-30T10:00:00Z"
    assert set(loaded["seen"]["issue_ids"]) == {1001, 1002}
    assert "updated_at" in loaded.get("meta", {})


def test_full_poll_cycle(tmp_path: Path) -> None:
    """Simulates one complete daemon loop iteration:
      - Mock GH returns one new labeled issue
      - State is updated with the new seen ID and watermark
      - Triggers are dispatched (dry_run=True)
      - scan_all_outboxes returns nothing (no agent sessions active)
    """
    from sciencehands.app.session_manager import SessionManager, SessionRegistry
    from sciencehands.app.actions import scan_all_outboxes

    state_path = tmp_path / "state.json"
    registry_path = tmp_path / "registry.json"
    state = _fresh_state()

    registry = SessionRegistry(path=registry_path)
    session_mgr = SessionManager(
        agent_role=AgentRole.COADVISOR.value,
        registry=registry,
        max_cosolvers=2,
    )

    gh = _mock_gh()

    # GH returns one new issue with label
    issue_obj = {
        "id": 9001,
        "number": 42,
        "title": "Run experiment",
        "body": "Please analyze results.",
        "html_url": f"https://github.com/{REPO}/issues/42",
        "created_at": "2026-03-30T15:00:00Z",
        "labels": [{"name": "sciencehands"}],
        "user": {"login": "researcher"},
    }
    pr_obj_list: list = []
    comment_list: list = []
    review_comment_list: list = []
    tag_list: list = []

    def _gh_get(path, params=None):
        if path.endswith("/issues") or "/issues?" in path:
            return [issue_obj]
        if path.endswith("/pulls") or "/pulls?" in path:
            return pr_obj_list
        if "issues/comments" in path:
            return comment_list
        if "pulls/comments" in path:
            return review_comment_list
        if path.endswith("/tags") or "/tags?" in path:
            return tag_list
        return {}

    gh.get.side_effect = _gh_get

    # Run one poll cycle (mirrors the daemon loop body)
    triggers = []
    triggers += poll_new_issues_created_with_label(gh, REPO, TAG, MENTION, state)
    triggers += poll_new_prs_created_with_label(gh, REPO, TAG, state)
    triggers += poll_issue_and_pr_issue_comments(
        gh, REPO, TAG, MENTION, SELF_LOGIN, state
    )
    triggers += poll_pr_review_comments(gh, REPO, TAG, MENTION, SELF_LOGIN, state)
    triggers += poll_sciencehands_git_tags(gh, REPO, TAG, state)

    assert len(triggers) == 1
    assert triggers[0].kind == "issue_created"

    # Save state (as daemon does when triggers are found)
    save_state(state_path, state)

    # Dispatch (dry_run — no tmux spawned)
    dispatch_triggers(
        triggers=triggers,
        session_mgr=session_mgr,
        runner_script_path=str(tmp_path / "runner.py"),
        dry_run=True,
        agent_role_config="default.yaml",
        execution_environment="default",
    )

    save_state(state_path, state)

    # Outbox scan — no sessions active, should return empty
    assert scan_all_outboxes(session_mgr) == []

    # Verify state was persisted
    persisted = load_state(state_path)
    assert 9001 in persisted["seen"]["issue_ids"]
    assert persisted["watermarks"]["issues_created_after"] == "2026-03-30T15:00:00Z"

    # Second poll cycle — same issue should NOT produce triggers (already seen)
    state2 = load_state(state_path)
    assert poll_new_issues_created_with_label(gh, REPO, TAG, MENTION, state2) == []


def test_utility_functions() -> None:
    """Tests for helper utilities: contains_mention, label_matches_sciencehands, parse_iso."""
    assert contains_mention("hey @sciencehands help!", "@sciencehands")
    assert not contains_mention("no mention here", "@sciencehands")
    assert contains_mention("HEY @SCIENCEHANDS!", "@sciencehands")
    assert not contains_mention(None, "@sciencehands")

    assert label_matches_sciencehands("sciencehands", "sciencehands")
    assert label_matches_sciencehands("sciencehands-v2", "sciencehands")
    assert not label_matches_sciencehands("unrelated", "sciencehands")

    dt = parse_iso("2026-02-11T22:35:31Z")
    assert (dt.year, dt.month, dt.day) == (2026, 2, 11)


def test_prime_discussion_prevents_replay() -> None:
    """Regression test for issue #69: restarting the daemon on a repo with a
    pre-existing discussion thread replays all existing comments.

    Simulates the migration scenario where the state has watermarks set (not
    fresh) but discussion_comment_ids is empty (migrated from an older state
    that pre-dates discussion comment tracking).  Verifies that:

    1. _prime_discussion_comments populates seen IDs from the live discussion.
    2. poll_team_discussion_comments no longer triggers on already-seen comments
       after priming — only genuinely new ones trigger.
    """
    gh = _mock_gh()

    # State with watermarks set (not "fresh") but empty discussion_comment_ids,
    # simulating a state file migrated from an older version.
    state: Dict[str, Any] = {
        "version": 2,
        "watermarks": {
            "issues_created_after": "2026-01-01T00:00:00Z",
            "prs_created_after": "2026-01-01T00:00:00Z",
            "issue_comments_after": "2026-01-01T00:00:00Z",
            "review_comments_after": "2026-01-01T00:00:00Z",
            "tags_checked_at": None,
        },
        "seen": {
            "issue_ids": [],
            "pr_ids": [],
            "comment_ids": [],
            "review_comment_ids": [],
            "tag_refs": [],
            "discussion_comment_ids": [],
        },
        # Cached discussion reference from a previous run, marked freshly
        # validated so _find_team_discussion does not spend a re-check query
        # here — that path has its own tests in test_team_discussion_cache.py.
        "team_discussion_id": "DI_kwDOTest",
        "team_discussion_number": 37,
        "team_discussion_checked_at": datetime.now(timezone.utc).isoformat(),
        "meta": {},
    }

    existing_ids = ["DC_kwDO_1", "DC_kwDO_2", "DC_kwDO_3"]
    new_id = "DC_kwDO_4"

    # -- Part 1: capture baseline behavior before priming --
    gh.graphql.return_value = {
        "repository": {
            "discussion": {
                "comments": {
                    "nodes": [
                        {
                            "id": cid,
                            "body": f"old comment {i}",
                            "createdAt": "2025-12-01T00:00:00Z",
                            "author": {"login": "user"},
                        }
                        for i, cid in enumerate(existing_ids)
                    ]
                }
            }
        }
    }
    bug_triggers = poll_team_discussion_comments(gh, REPO, SELF_LOGIN, state)
    assert len(bug_triggers) in (0, 3)

    # Reset seen IDs to simulate a fresh restart (state file lost).
    state["seen"]["discussion_comment_ids"] = []

    # -- Part 2: apply the FIX via _prime_discussion_comments --
    gh.graphql.return_value = {
        "repository": {
            "discussion": {
                "comments": {
                    "nodes": [{"id": cid} for cid in existing_ids]
                }
            }
        }
    }
    _prime_discussion_comments(gh, REPO, state)
    assert set(state["seen"]["discussion_comment_ids"]) == set(existing_ids)

    # -- Part 3: first poll after priming — only the NEW comment should trigger --
    gh.graphql.return_value = {
        "repository": {
            "discussion": {
                "comments": {
                    "nodes": [
                        {
                            "id": cid,
                            "body": f"old comment {i}",
                            "createdAt": "2025-12-01T00:00:00Z",
                            "author": {"login": "user"},
                        }
                        for i, cid in enumerate(existing_ids)
                    ]
                    + [
                        {
                            "id": new_id,
                            "body": f"brand new comment for {MENTION}",
                            "createdAt": "2026-06-30T00:00:00Z",
                            "author": {"login": "user"},
                        }
                    ]
                }
            }
        }
    }
    triggers = poll_team_discussion_comments(gh, REPO, SELF_LOGIN, state)

    assert len(triggers) == 1
    assert triggers[0].key == f"disc_comment_{new_id}"


def test_poll_issues_created_at_equal_watermark_is_ignored() -> None:
    gh = _mock_gh()
    state = _fresh_state()
    state["watermarks"]["issues_created_after"] = "2026-03-30T10:00:00Z"
    gh.get.return_value = [
        {
            "id": 1010,
            "number": 10,
            "title": "Equal watermark",
            "body": "@sciencehands please run",
            "html_url": f"https://github.com/{REPO}/issues/10",
            "created_at": "2026-03-30T10:00:00Z",
            "labels": [{"name": "sciencehands"}],
            "user": {"login": "alice"},
        }
    ]

    triggers = poll_new_issues_created_with_label(gh, REPO, TAG, MENTION, state)
    assert triggers == []
    assert state["seen"]["issue_ids"] == []
    assert state["watermarks"]["issues_created_after"] == "2026-03-30T10:00:00Z"


def test_poll_issues_untriggered_issue_not_added_to_seen() -> None:
    """An un-labeled, un-mentioned Issue must NOT be recorded in `seen` (it only
    grows when a trigger actually fires). Otherwise a later label/mention on that
    same Issue would be permanently ignored. Regression guard for the seen/append
    indentation fix in poll_new_issues_created_with_label."""
    gh = _mock_gh()
    state = _fresh_state()
    gh.get.return_value = [
        {
            "id": 1011,
            "number": 11,
            "title": "No label, no mention",
            "body": "just a normal issue",
            "html_url": f"https://github.com/{REPO}/issues/11",
            "created_at": "2026-03-30T10:00:00Z",
            "labels": [],
            "user": {"login": "alice"},
        }
    ]

    triggers = poll_new_issues_created_with_label(gh, REPO, TAG, MENTION, state)

    assert triggers == []
    # The Issue was inspected but must remain un-seen so a future label triggers it.
    assert state["seen"]["issue_ids"] == []
    # Watermark still advances so we don't re-scan this window forever.
    assert state["watermarks"]["issues_created_after"] == "2026-03-30T10:00:00Z"


def test_poll_prs_created_at_equal_watermark_still_processed() -> None:
    """PRs use a strict `<` watermark (unlike Issues' `<=`), so a PR created
    exactly AT the watermark is still processed. Regression guard for the PR
    watermark comparison."""
    gh = _mock_gh()
    state = _fresh_state()
    state["watermarks"]["prs_created_after"] = "2026-03-30T10:00:00Z"

    pr_obj = {
        "id": 3010,
        "number": 12,
        "title": "Equal-watermark PR",
        "body": "body",
        "html_url": f"https://github.com/{REPO}/pull/12",
        "created_at": "2026-03-30T10:00:00Z",
        "user": {"login": "carol"},
    }
    issue_obj = {
        "number": 12,
        "html_url": f"https://github.com/{REPO}/pull/12",
        "title": "Equal-watermark PR",
        "labels": [{"name": "sciencehands"}],
        "pull_request": {},
    }

    def _gh_get(path, params=None):
        return [pr_obj] if path.endswith("/pulls") else issue_obj

    gh.get.side_effect = _gh_get

    triggers = poll_new_prs_created_with_label(gh, REPO, TAG, state)

    assert len(triggers) == 1
    assert triggers[0].kind == "pr_created"
    assert 3010 in state["seen"]["pr_ids"]


def test_poll_prs_unlabeled_pr_not_added_to_seen() -> None:
    """An unlabeled PR must not be recorded in `seen`, so a later label on it can
    still trigger. Mirrors the Issue seen/append fix on the PR path."""
    gh = _mock_gh()
    state = _fresh_state()

    pr_obj = {
        "id": 3011,
        "number": 13,
        "title": "Unlabeled PR",
        "body": "body",
        "html_url": f"https://github.com/{REPO}/pull/13",
        "created_at": "2026-03-30T11:00:00Z",
        "user": {"login": "carol"},
    }
    issue_obj = {
        "number": 13,
        "html_url": f"https://github.com/{REPO}/pull/13",
        "title": "Unlabeled PR",
        "labels": [],  # no sciencehands label
        "pull_request": {},
    }

    def _gh_get(path, params=None):
        return [pr_obj] if path.endswith("/pulls") else issue_obj

    gh.get.side_effect = _gh_get

    triggers = poll_new_prs_created_with_label(gh, REPO, TAG, state)

    assert triggers == []
    assert state["seen"]["pr_ids"] == []


def test_poll_team_discussion_comments_no_discussion() -> None:
    gh = _mock_gh()
    state = _fresh_state()
    with patch("sciencehands.app.app._find_team_discussion", return_value=None):
        triggers = poll_team_discussion_comments(gh, REPO, SELF_LOGIN, state)
    assert triggers == []


def test_poll_team_discussion_comments_graphql_error_returns_empty() -> None:
    gh = _mock_gh()
    state = _fresh_state()
    with patch(
        "sciencehands.app.app._find_team_discussion",
        return_value={"id": "DI_1", "number": 37},
    ):
        gh.graphql.side_effect = RuntimeError("boom")
        triggers = poll_team_discussion_comments(gh, REPO, SELF_LOGIN, state)
    assert triggers == []
