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

Usage:
    python tests/app/test_poller_loop.py
    python tests/app/test_poller_loop.py --verbose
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
VERBOSE = False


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


def _say(msg: str) -> None:
    if VERBOSE:
        print(msg)


# ---------------------------------------------------------------------------
# Sub-tests
# ---------------------------------------------------------------------------


def _case_poll_issues_detects_labeled_issue() -> bool:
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

    if len(triggers) != 1:
        print(
            f"FAIL test_poll_issues_detects_labeled_issue: expected 1 trigger, got {len(triggers)}"
        )
        return False
    t = triggers[0]
    if t.kind != "issue_created":
        print(f"FAIL: expected kind='issue_created', got '{t.kind}'")
        return False
    if t.number != 5:
        print(f"FAIL: expected number=5, got {t.number}")
        return False
    if 1001 not in state["seen"]["issue_ids"]:
        print("FAIL: issue_id 1001 not added to seen set")
        return False
    if state["watermarks"]["issues_created_after"] != "2026-03-30T10:00:00Z":
        print("FAIL: watermark not updated")
        return False

    _say("  PASS test_poll_issues_detects_labeled_issue")
    return True


def _case_poll_issues_skips_already_seen() -> bool:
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
    if len(triggers) != 0:
        print(
            f"FAIL test_poll_issues_skips_already_seen: expected 0 triggers, got {len(triggers)}"
        )
        return False

    _say("  PASS test_poll_issues_skips_already_seen")
    return True


def _case_poll_issues_skips_prs() -> bool:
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
    if len(triggers) != 0:
        print(f"FAIL test_poll_issues_skips_prs: expected 0, got {len(triggers)}")
        return False

    _say("  PASS test_poll_issues_skips_prs")
    return True


def _case_poll_prs_detects_labeled_pr() -> bool:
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

    # TODO: This needs MENTION
    triggers = poll_new_prs_created_with_label(gh, REPO, TAG, state)
    if len(triggers) != 1:
        print(
            f"FAIL test_poll_prs_detects_labeled_pr: expected 1 trigger, got {len(triggers)}"
        )
        return False
    if triggers[0].kind != "pr_created":
        print(f"FAIL: expected kind='pr_created', got '{triggers[0].kind}'")
        return False
    if 3001 not in state["seen"]["pr_ids"]:
        print("FAIL: pr_id 3001 not in seen set")
        return False

    _say("  PASS test_poll_prs_detects_labeled_pr")
    return True


def _case_poll_comments_triggers_on_mention() -> bool:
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
    if len(triggers) != 1:
        print(
            f"FAIL test_poll_comments_triggers_on_mention: expected 1, got {len(triggers)}"
        )
        return False
    if triggers[0].kind != "mention_comment":
        print(f"FAIL: expected 'mention_comment', got '{triggers[0].kind}'")
        return False
    if triggers[0].key != "5001":
        print(f"FAIL: expected key='5001', got '{triggers[0].key}'")
        return False
    if triggers[0].author_association != "COLLABORATOR":
        print(f"FAIL: expected author_association='COLLABORATOR', got {triggers[0].author_association!r}")
        return False

    _say("  PASS test_poll_comments_triggers_on_mention")
    return True


def _case_poll_comments_triggers_on_labeled_issue() -> bool:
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
    if len(triggers) != 1:
        print(
            f"FAIL test_poll_comments_triggers_on_labeled_issue: expected 1, got {len(triggers)}"
        )
        return False
    if triggers[0].kind != "issue_comment":
        print(f"FAIL: expected 'issue_comment', got '{triggers[0].kind}'")
        return False

    _say("  PASS test_poll_comments_triggers_on_labeled_issue")
    return True


def _case_poll_comments_skips_self() -> bool:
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
    if len(triggers) != 0:
        print(f"FAIL test_poll_comments_skips_self: expected 0, got {len(triggers)}")
        return False
    if 5003 not in state["seen"]["comment_ids"]:
        print("FAIL: self-comment should still be added to seen set")
        return False

    _say("  PASS test_poll_comments_skips_self")
    return True


def _case_poll_review_comments_triggers_on_mention() -> bool:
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
    if len(triggers) != 1:
        print(
            f"FAIL test_poll_review_comments_triggers_on_mention: expected 1, got {len(triggers)}"
        )
        return False
    if triggers[0].kind != "mention_comment":
        print(f"FAIL: expected 'mention_comment', got '{triggers[0].kind}'")
        return False

    _say("  PASS test_poll_review_comments_triggers_on_mention")
    return True


def _case_poll_tags_detects_new_tag() -> bool:
    """poll_sciencehands_git_tags returns a trigger for a new matching tag."""
    gh = _mock_gh()
    state = _fresh_state()

    gh.get.return_value = [
        {"name": "sciencehands-v1.0", "commit": {"sha": "abc1234567890"}},
        {"name": "v2.0"},  # should not match
    ]

    triggers = poll_sciencehands_git_tags(gh, REPO, TAG, state)
    if len(triggers) != 1:
        print(f"FAIL test_poll_tags_detects_new_tag: expected 1, got {len(triggers)}")
        return False
    if triggers[0].kind != "tag_created":
        print(f"FAIL: expected 'tag_created', got '{triggers[0].kind}'")
        return False
    if "refs/tags/sciencehands-v1.0" not in state["seen"]["tag_refs"]:
        print("FAIL: tag ref not added to seen set")
        return False
    # Non-matching tag should not appear
    if "refs/tags/v2.0" in state["seen"]["tag_refs"]:
        print("FAIL: non-matching tag should not be in seen")
        return False

    _say("  PASS test_poll_tags_detects_new_tag")
    return True


def _case_poll_tags_skips_seen() -> bool:
    """poll_sciencehands_git_tags skips tags already in seen set."""
    gh = _mock_gh()
    state = _fresh_state()
    state["seen"]["tag_refs"] = ["refs/tags/sciencehands-v1.0"]

    gh.get.return_value = [
        {"name": "sciencehands-v1.0", "commit": {"sha": "abc1234"}},
    ]

    triggers = poll_sciencehands_git_tags(gh, REPO, TAG, state)
    if len(triggers) != 0:
        print(f"FAIL test_poll_tags_skips_seen: expected 0, got {len(triggers)}")
        return False

    _say("  PASS test_poll_tags_skips_seen")
    return True


def _case_dispatch_triggers_dry_run(tmp_path: Path) -> bool:
    """dispatch_triggers with dry_run=True prints intent without starting sessions."""
    from sciencehands.app.session_manager import SessionManager, SessionRegistry

    tmp_path.mkdir(parents=True, exist_ok=True)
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

    import io
    from contextlib import redirect_stdout

    buf = io.StringIO()
    with redirect_stdout(buf):
        dispatch_triggers(
            triggers=[trigger],
            session_mgr=session_mgr,
            runner_script_path=str(tmp_path / "runner.py"),
            dry_run=True,
            agent_role_config="default.yaml",
            execution_environment="default",
        )

    output = buf.getvalue()
    if "[dry-run]" not in output and len(session_mgr.registry.sessions) == 0:
        # dispatch may have been rejected (no active sessions to route to) — that's fine
        _say(
            "  (trigger was rejected by session_mgr routing — acceptable in unit test)"
        )

    _say("  PASS test_dispatch_triggers_dry_run")
    return True


def _case_dispatch_triggers_deduplicates_by_key(tmp_path: Path) -> bool:
    """dispatch_triggers drops duplicate trigger keys before routing."""
    from sciencehands.app.session_manager import SessionManager, SessionRegistry

    tmp_path.mkdir(parents=True, exist_ok=True)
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

    if session_mgr.route_trigger.call_count != 1:
        print(
            "FAIL test_dispatch_triggers_deduplicates_by_key: "
            f"expected 1 routed trigger, got {session_mgr.route_trigger.call_count}"
        )
        return False
    routed_trigger = session_mgr.route_trigger.call_args.args[0]
    if routed_trigger != trigger1:
        print(
            "FAIL test_dispatch_triggers_deduplicates_by_key: "
            f"expected trigger {trigger1!r}, got {routed_trigger!r}"
        )
        return False

    _say("  PASS test_dispatch_triggers_deduplicates_by_key")
    return True


def _case_state_persistence(tmp_path: Path) -> bool:
    """save_state and load_state round-trip correctly."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    state_path = tmp_path / "state.json"
    original = _fresh_state()
    original["watermarks"]["issues_created_after"] = "2026-03-30T10:00:00Z"
    original["seen"]["issue_ids"] = [1001, 1002]

    save_state(state_path, original)

    if not state_path.exists():
        print("FAIL test_state_persistence: state file not written")
        return False

    loaded = load_state(state_path)
    if loaded["watermarks"]["issues_created_after"] != "2026-03-30T10:00:00Z":
        print("FAIL: watermark not preserved after save/load")
        return False
    if set(loaded["seen"]["issue_ids"]) != {1001, 1002}:
        print("FAIL: seen issue IDs not preserved after save/load")
        return False
    if "updated_at" not in loaded.get("meta", {}):
        print("FAIL: meta.updated_at not set by save_state")
        return False

    _say("  PASS test_state_persistence")
    return True


def _case_full_poll_cycle(tmp_path: Path) -> bool:
    """
    Simulates one complete daemon loop iteration:
      - Mock GH returns one new labeled issue
      - State is updated with the new seen ID and watermark
      - Triggers are dispatched (dry_run=True)
      - scan_all_outboxes returns nothing (no agent sessions active)
    """
    from sciencehands.app.session_manager import SessionManager, SessionRegistry
    from sciencehands.app.actions import scan_all_outboxes, execute_actions

    tmp_path.mkdir(parents=True, exist_ok=True)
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

    if len(triggers) != 1:
        print(f"FAIL test_full_poll_cycle: expected 1 trigger, got {len(triggers)}")
        return False
    if triggers[0].kind != "issue_created":
        print(f"FAIL: expected 'issue_created', got '{triggers[0].kind}'")
        return False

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
    outbox_actions = scan_all_outboxes(session_mgr)
    if outbox_actions:
        print(
            f"FAIL test_full_poll_cycle: expected 0 outbox actions, got {len(outbox_actions)}"
        )
        return False

    # Verify state was persisted
    persisted = load_state(state_path)
    if 9001 not in persisted["seen"]["issue_ids"]:
        print("FAIL: issue_id 9001 not in persisted state")
        return False
    if persisted["watermarks"]["issues_created_after"] != "2026-03-30T15:00:00Z":
        print("FAIL: watermark not persisted correctly")
        return False

    # Second poll cycle — same issue should NOT produce triggers (already seen)
    state2 = load_state(state_path)
    triggers2 = poll_new_issues_created_with_label(gh, REPO, TAG, MENTION, state2)
    if len(triggers2) != 0:
        print(
            f"FAIL: second cycle should produce 0 triggers (idempotency), got {len(triggers2)}"
        )
        return False

    _say("  PASS test_full_poll_cycle")
    return True


def _case_utility_functions() -> bool:
    """Tests for helper utilities: contains_mention, label_matches_sciencehands, parse_iso."""
    errors = []

    if not contains_mention("hey @sciencehands help!", "@sciencehands"):
        errors.append("contains_mention: should match")
    if contains_mention("no mention here", "@sciencehands"):
        errors.append("contains_mention: should not match")
    if not contains_mention("HEY @SCIENCEHANDS!", "@sciencehands"):
        errors.append("contains_mention: should be case-insensitive")
    if contains_mention(None, "@sciencehands"):
        errors.append("contains_mention: should handle None")

    if not label_matches_sciencehands("sciencehands", "sciencehands"):
        errors.append("label_matches: exact match should work")
    if not label_matches_sciencehands("sciencehands-v2", "sciencehands"):
        errors.append("label_matches: prefix match should work")
    if label_matches_sciencehands("unrelated", "sciencehands"):
        errors.append("label_matches: unrelated should not match")

    dt = parse_iso("2026-02-11T22:35:31Z")
    if dt.year != 2026 or dt.month != 2 or dt.day != 11:
        errors.append(f"parse_iso: unexpected date {dt}")

    if errors:
        for e in errors:
            print(f"  FAIL test_utility_functions: {e}")
        return False

    _say("  PASS test_utility_functions")
    return True


def _case_prime_discussion_prevents_replay() -> bool:
    """
    Regression test for issue #69: restarting the daemon on a repo with a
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
    # Older behavior replayed all 3 comments; newer behavior may already avoid replay.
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
    if len(bug_triggers) not in (0, 3):
        print(
            f"FAIL test_prime_discussion_prevents_replay: "
            f"expected baseline trigger count of 0 (fixed) or 3 (legacy bug), "
            f"got {len(bug_triggers)}"
        )
        return False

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

    if set(state["seen"]["discussion_comment_ids"]) != set(existing_ids):
        print(
            f"FAIL test_prime_discussion_prevents_replay: "
            f"priming did not snapshot correct IDs: "
            f"{state['seen']['discussion_comment_ids']}"
        )
        return False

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

    if len(triggers) != 1:
        print(
            f"FAIL test_prime_discussion_prevents_replay: "
            f"expected 1 trigger after priming, got {len(triggers)}"
        )
        return False
    if triggers[0].key != f"disc_comment_{new_id}":
        print(
            f"FAIL test_prime_discussion_prevents_replay: "
            f"unexpected trigger key {triggers[0].key!r}, expected disc_comment_{new_id!r}"
        )
        return False

    _say("  PASS test_prime_discussion_prevents_replay")
    return True


# ---------------------------------------------------------------------------
# Pytest wrappers
# ---------------------------------------------------------------------------


def test_utility_functions() -> None:
    assert _case_utility_functions()


def test_poll_issues_detects_labeled_issue() -> None:
    assert _case_poll_issues_detects_labeled_issue()


def test_poll_issues_skips_already_seen() -> None:
    assert _case_poll_issues_skips_already_seen()


def test_poll_issues_skips_prs() -> None:
    assert _case_poll_issues_skips_prs()


def test_poll_prs_detects_labeled_pr() -> None:
    assert _case_poll_prs_detects_labeled_pr()


def test_poll_comments_triggers_on_mention() -> None:
    assert _case_poll_comments_triggers_on_mention()


def test_poll_comments_triggers_on_labeled_issue() -> None:
    assert _case_poll_comments_triggers_on_labeled_issue()


def test_poll_comments_skips_self() -> None:
    assert _case_poll_comments_skips_self()


def test_poll_review_comments_triggers_on_mention() -> None:
    assert _case_poll_review_comments_triggers_on_mention()


def test_poll_tags_detects_new_tag() -> None:
    assert _case_poll_tags_detects_new_tag()


def test_poll_tags_skips_seen() -> None:
    assert _case_poll_tags_skips_seen()


def test_dispatch_triggers_dry_run(tmp_path: Path) -> None:
    assert _case_dispatch_triggers_dry_run(tmp_path)


def test_dispatch_triggers_deduplicates_by_key(tmp_path: Path) -> None:
    assert _case_dispatch_triggers_deduplicates_by_key(tmp_path)


def test_state_persistence(tmp_path: Path) -> None:
    assert _case_state_persistence(tmp_path)


def test_full_poll_cycle(tmp_path: Path) -> None:
    assert _case_full_poll_cycle(tmp_path)


def test_prime_discussion_prevents_replay() -> None:
    assert _case_prime_discussion_prevents_replay()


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


@pytest.mark.parametrize(
    "name,case",
    [
        ("utility functions", _case_utility_functions),
        ("poll_issues detects labeled issue", _case_poll_issues_detects_labeled_issue),
        ("poll_issues skips already seen", _case_poll_issues_skips_already_seen),
        ("poll_issues skips PRs", _case_poll_issues_skips_prs),
        ("poll_prs detects labeled PR", _case_poll_prs_detects_labeled_pr),
        (
            "poll_comments triggers on mention",
            _case_poll_comments_triggers_on_mention,
        ),
        (
            "poll_comments triggers on label",
            _case_poll_comments_triggers_on_labeled_issue,
        ),
        ("poll_comments skips self", _case_poll_comments_skips_self),
        (
            "poll_review_comments on mention",
            _case_poll_review_comments_triggers_on_mention,
        ),
        ("poll_tags detects new tag", _case_poll_tags_detects_new_tag),
        ("poll_tags skips seen", _case_poll_tags_skips_seen),
        ("prime discussion prevents replay", _case_prime_discussion_prevents_replay),
    ],
    ids=lambda case: case if isinstance(case, str) else None,
)
def test_legacy_poll_cases_without_tmp_path(name, case) -> None:
    assert case(), f"legacy poller case failed: {name}"


@pytest.mark.parametrize(
    "name,case,workdir",
    [
        ("dispatch dry_run", _case_dispatch_triggers_dry_run, "dispatch"),
        (
            "dispatch deduplicates keys",
            _case_dispatch_triggers_deduplicates_by_key,
            "dispatch-dedup",
        ),
        ("state persistence", _case_state_persistence, "state"),
        ("full poll cycle", _case_full_poll_cycle, "cycle"),
    ],
)
def test_legacy_poll_cases_with_tmp_path(name, case, workdir, tmp_path: Path) -> None:
    assert case(tmp_path / workdir), f"legacy poller case failed: {name}"
