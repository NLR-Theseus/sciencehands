import pytest

from sciencehands.app.base_runner import (
    build_GitHub_IssuePR_message,
    build_GitHub_trigger_prompt,
)
from sciencehands.app.data_models import Trigger


@pytest.mark.parametrize(
    "kind",
    [
        "issue_created",
        "pr_created",
        "mention_comment",
        "issue_comment",
        "pr_comment",
        "resumed",
        "coadvisor_notification",
        "cosolver_notification",
        "session_crashed",
        "team_heartbeat",
        "discussion_comment",
        "cosolver_task",
        "swe_agent_task",
    ],
)
def test_trigger_inputs_survive_initial_and_followup_prompts(kind):
    trigger = Trigger(
        kind=kind,
        title="distinct trigger title",
        body="distinct trigger body",
        url="https://github.com/owner/repo/issues/42",
        actor="trigger-author",
        key="test-key",
        repo="owner/repo",
        number=42,
        review_comment_id=123,
        is_user_mention=True,
    )
    initial = build_GitHub_trigger_prompt(trigger, "distinct thread context")
    followup = build_GitHub_IssuePR_message(trigger, "distinct thread context")

    for prompt in (initial, followup):
        assert "distinct trigger title" in prompt
        assert "distinct trigger body" in prompt
        assert "distinct thread context" in prompt
        assert trigger.url in prompt
        assert trigger.actor in prompt
        assert "Review comment thread id: 123" in prompt
        assert "User mention: yes" in prompt


def test_initial_prompt_keeps_trigger_body_when_issue_fetch_fails():
    trigger = Trigger(
        kind="issue_created",
        title="issue title",
        body="original issue body",
        url="",
        actor="author",
        key="test-key",
        repo="owner/repo",
        number=42,
    )

    prompt = build_GitHub_trigger_prompt(trigger, "(failed to fetch issue #42)")

    assert "original issue body" in prompt
    assert "(failed to fetch issue #42)" in prompt


def test_initial_prompt_keeps_title_for_trigger_without_body():
    trigger = Trigger(
        kind="tag_created",
        title="release v1.2",
        body=None,
        url="",
        actor="author",
        key="test-key",
        repo="owner/repo",
        number=None,
    )

    assert "release v1.2" in build_GitHub_trigger_prompt(trigger, "")
