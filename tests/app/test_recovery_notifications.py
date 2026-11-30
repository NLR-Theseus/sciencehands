import json
import time
from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import MagicMock
from types import SimpleNamespace

import pytest
from requests.exceptions import ConnectionError

from sciencehands.app import recovery_notifications as recovery
from sciencehands.app.data_models import Trigger
from sciencehands.app.session_manager import trigger_from_dict, trigger_to_dict


@pytest.fixture
def trigger():
    return Trigger(
        kind="mention_comment", url="https://github.com/acme/lab/issues/2",
        title="request", body="@sciencehands help", actor="human",
        key="123", repo="acme/lab", number=2,
    )


def ready(workspace, trigger, status="error", progress=False):
    path = recovery.track_trigger(workspace, trigger)
    recovery.complete_trigger(
        path, conversation_id="conversation", status=status, progress=progress, detail="failure",
    )
    return path


def github():
    gh = MagicMock()
    gh.get.return_value = []
    return gh


def test_issue_notice_posts_once_across_repeated_scans(tmp_path, trigger):
    path = ready(tmp_path, trigger)
    gh = github()
    assert recovery.notify_pending(tmp_path, gh, "bot") == 1
    assert recovery.notify_pending(tmp_path, gh, "bot") == 0
    gh.post.assert_called_once()
    endpoint, payload = gh.post.call_args.args
    assert endpoint == "/repos/acme/lab/issues/2/comments"
    assert "recovery needed" in payload["body"]
    assert "@sciencehands" not in payload["body"].lower()
    assert "failure" not in payload["body"]
    assert json.loads(path.read_text())["state"] == "sent"


def test_discussion_reply_uses_original_parent(tmp_path, trigger):
    trigger = replace(trigger, kind="discussion_comment", discussion_comment_id="comment-node")
    ready(tmp_path, trigger)
    gh = github()
    gh.graphql.side_effect = [
        {"node": {"discussion": {"id": "discussion-node"}, "replies": {
            "nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None},
        }}},
        {"addDiscussionComment": {"comment": {"id": "reply"}}},
    ]
    assert recovery.notify_pending(tmp_path, gh, "bot") == 1
    query, variables = gh.graphql.call_args.args
    assert "replyToId:$parent" in query
    assert variables["parent"] == "comment-node"
    assert variables["id"] == "discussion-node"
    gh.post.assert_not_called()


def test_inline_pr_comment_replies_on_review_thread(tmp_path, trigger):
    trigger = replace(trigger, review_comment_id=99)
    assert trigger_from_dict(trigger_to_dict(trigger)) == trigger
    ready(tmp_path, trigger)
    gh = github()
    assert recovery.notify_pending(tmp_path, gh, "bot") == 1
    assert gh.post.call_args.args[0] == "/repos/acme/lab/pulls/2/comments/99/replies"


@pytest.mark.parametrize("status", ["error", "stuck", "unknown", "finished", "idle"])
def test_terminal_failure_or_zero_progress_gets_notice(tmp_path, trigger, status):
    ready(tmp_path, trigger, status=status)
    assert recovery.notify_pending(tmp_path, github(), "bot") == 1


@pytest.mark.parametrize("status", ["paused", "running", "waiting_for_confirmation", "deleting"])
def test_non_failure_waiting_states_do_not_get_notices(tmp_path, trigger, status):
    ready(tmp_path, trigger, status=status)
    gh = github()
    assert recovery.notify_pending(tmp_path, gh, "bot") == 0
    gh.post.assert_not_called()


def test_progressful_normal_turn_does_not_get_notice(tmp_path, trigger):
    ready(tmp_path, trigger, status="finished", progress=True)
    gh = github()
    assert recovery.notify_pending(tmp_path, gh, "bot") == 0
    gh.post.assert_not_called()


def test_unavailable_progress_not_treated_as_zero_progress(tmp_path, trigger):
    ready(tmp_path, trigger, status="unknown", progress=None)
    gh = github()
    assert recovery.notify_pending(tmp_path, gh, "bot") == 0
    gh.post.assert_not_called()


def test_error_after_normal_reply_suppresses_redundant_notice(tmp_path, trigger):
    ready(tmp_path, trigger, progress=True)
    gh = github()
    gh.get.return_value = [{
        "user": {"login": "bot"}, "body": "Here's my reply",
        "created_at": datetime.now(timezone.utc).isoformat(),
    }]
    assert recovery.notify_pending(tmp_path, gh, "bot") == 0
    gh.post.assert_not_called()


@pytest.mark.parametrize("kind", ["rate-limit", "access"])
def test_automated_notice_in_the_thread_does_not_count_as_an_answer(tmp_path, trigger, kind):
    ready(tmp_path, trigger, progress=True)
    gh = github()
    gh.get.return_value = [{
        "user": {"login": "bot"},
        "body": "**ScienceHands: rate limit reached.** ...\n\n" + recovery.notice_marker(kind),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }]
    gh.post.return_value = {"id": 9}
    assert recovery.notify_pending(tmp_path, gh, "bot") == 1


def test_remote_marker_covers_post_success_before_local_checkpoint(tmp_path, trigger):
    path = ready(tmp_path, trigger)
    gh = github()
    gh.get.return_value = [{
        "user": {"login": "bot"},
        "body": f"<!-- sciencehands:recovery:{path.stem} -->",
    }]
    assert recovery.notify_pending(tmp_path, gh, "bot") == 0
    gh.post.assert_not_called()
    assert json.loads(path.read_text())["state"] == "sent"


def test_failed_post_remains_retryable_and_logs_error(tmp_path, trigger, caplog):
    path = ready(tmp_path, trigger)
    gh = github()
    gh.post.side_effect = ConnectionError("GitHub unreachable")
    assert recovery.notify_pending(tmp_path, gh, "bot") == 0
    assert "will retry" in caplog.text
    assert json.loads(path.read_text())["state"] == "ready"
    gh.post.side_effect = None
    assert recovery.notify_pending(tmp_path, gh, "bot") == 1


def test_missing_post_confirmation_keeps_notice_retryable(tmp_path, trigger, caplog):
    path = ready(tmp_path, trigger)
    gh = github()
    gh.post.return_value = {"id": None}
    assert recovery.notify_pending(tmp_path, gh, "bot") == 0
    assert json.loads(path.read_text())["state"] == "ready"
    assert "did not confirm" in caplog.text


def test_old_bot_comment_does_not_suppress_notice(tmp_path, trigger):
    ready(tmp_path, trigger)
    gh = github()
    gh.get.return_value = [{
        "user": {"login": "bot"}, "body": "Previous request",
        "created_at": "2020-01-01T00:00:00Z",
    }]
    assert recovery.notify_pending(tmp_path, gh, "bot") == 1


def test_previous_turn_reply_while_trigger_queued_does_not_suppress_notice(tmp_path, trigger, monkeypatch):
    monkeypatch.setattr(recovery.time, "time", lambda: 1_000.0)
    path = recovery.track_trigger(tmp_path, trigger)
    monkeypatch.setattr(recovery.time, "time", lambda: 2_000.0)
    recovery.start_trigger(path)
    recovery.complete_trigger(
        path, conversation_id="current", status="error", progress=False, detail="failure",
    )
    gh = github()
    gh.get.return_value = [{
        "user": {"login": "bot"}, "body": "Reply to the previous request",
        "created_at": datetime.fromtimestamp(1_500, timezone.utc).isoformat(),
    }]
    assert recovery.notify_pending(tmp_path, gh, "bot") == 1


def test_nonmention_internal_trigger_not_tracked(tmp_path, trigger):
    assert recovery.track_trigger(tmp_path, replace(trigger, kind="team_heartbeat")) is None
    assert recovery.track_trigger(tmp_path, replace(trigger, actor=None)) is None


@pytest.mark.parametrize("kind", ["issue_created", "pr_created"])
def test_created_issue_or_pr_only_notifies_explicit_user_mention(tmp_path, trigger, kind):
    created = replace(trigger, kind=kind)
    assert recovery.track_trigger(tmp_path, created) is None
    created = replace(created, is_user_mention=True)
    assert trigger_from_dict(trigger_to_dict(created)) == created
    ready(tmp_path, created)
    assert recovery.notify_pending(tmp_path, github(), "bot") == 1


def test_bot_authored_mention_does_not_get_notice(tmp_path, trigger):
    ready(tmp_path, replace(trigger, actor="bot"))
    gh = github()
    assert recovery.notify_pending(tmp_path, gh, "bot") == 0
    gh.post.assert_not_called()


def test_different_surfaces_with_same_numeric_key_do_not_collide(tmp_path, trigger):
    issue = recovery.track_trigger(tmp_path, trigger)
    inline = recovery.track_trigger(tmp_path, replace(trigger, review_comment_id=99))
    assert issue != inline


def test_tracking_repeated_trigger_preserves_sent_checkpoint(tmp_path, trigger):
    path = ready(tmp_path, trigger)
    recovery.notify_pending(tmp_path, github(), "bot")
    assert recovery.track_trigger(tmp_path, trigger) == path
    assert json.loads(path.read_text())["state"] == "sent"


def test_recent_startup_crash_notifies_queued_trigger(tmp_path, trigger):
    recovery.track_trigger(tmp_path, trigger)
    (tmp_path / "status.json").write_text(json.dumps({
        "status": "crashed", "detail": "LLM unavailable", "ts": time.time(),
    }))
    assert recovery.notify_pending(tmp_path, github(), "bot") == 1


def test_stale_startup_crash_does_not_fail_new_trigger(tmp_path, trigger):
    recovery.track_trigger(tmp_path, trigger)
    (tmp_path / "status.json").write_text(json.dumps({"status": "crashed", "ts": 0}))
    assert recovery.notify_pending(tmp_path, github(), "bot") == 0


def test_issue_comment_scan_paginates_before_posting(tmp_path, trigger):
    path = ready(tmp_path, trigger)
    gh = github()
    gh.get.side_effect = [
        [{"user": {"login": "human"}, "body": "comment"}] * 100,
        [{"user": {"login": "bot"}, "body": f"<!-- sciencehands:recovery:{path.stem} -->"}],
    ]
    assert recovery.notify_pending(tmp_path, gh, "bot") == 0
    assert gh.get.call_count == 2
    gh.post.assert_not_called()


def test_dispatch_tracks_initial_request_before_startup(tmp_path, trigger, monkeypatch):
    from sciencehands.app import app
    from sciencehands.app.data_models import AgentRole, AgentSession

    session = AgentSession(session_id="test-coadvisor", role=AgentRole.COADVISOR, repo=trigger.repo)
    manager = MagicMock()
    manager.route_trigger.return_value = SimpleNamespace(
        rejected_reason=None,
        targets=[SimpleNamespace(session=session, action="create_and_send")],
    )
    manager._main_session_id.return_value = session.session_id
    monkeypatch.setattr(app, "run_root", lambda: tmp_path)
    monkeypatch.setattr(app, "_build_runner_command", lambda *args, **kwargs: "runner")
    workspace = tmp_path / session.session_id

    def start(*args):
        assert len(list((workspace / recovery.DIRECTORY).glob("*.json"))) == 1

    manager.start_session.side_effect = start
    app.dispatch_triggers([trigger], manager, "runner.py", False, "default.yaml", "default")
    manager.start_session.assert_called_once()


def test_custom_mention_retained_for_created_pr_notice(trigger):
    from sciencehands.app.app import poll_new_prs_created_with_label

    gh = github()
    gh.get.side_effect = [
        [{
            "id": 5, "number": 2, "created_at": "2026-01-01T00:00:00Z",
            "body": "@custom-agent help", "user": {"login": "human"},
        }],
        {"labels": [{"name": "sciencehands"}]},
    ]
    state = {"seen": {"pr_ids": []}, "watermarks": {"prs_created_after": None}}
    triggers = poll_new_prs_created_with_label(
        gh, trigger.repo, "sciencehands", state, mention="@custom-agent",
    )
    assert len(triggers) == 1
    assert triggers[0].is_user_mention is True
