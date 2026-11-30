from __future__ import annotations

from sciencehands.app.data_models import Trigger
from sciencehands.app.session_manager import trigger_from_dict, trigger_to_dict


def test_trigger_roundtrip_preserves_discussion_comment_id() -> None:
    trigger = Trigger(
        kind="discussion_comment",
        url="https://github.com/acme/repo/discussions/12",
        title="Team Discussion comment from alice",
        body="Can you update my assignment?",
        actor="alice",
        key="disc_comment_abc123",
        repo="acme/repo",
        number=12,
        discussion_comment_id="DIC_kwDOExample4Cc1",
    )

    encoded = trigger_to_dict(trigger)
    decoded = trigger_from_dict(encoded)

    assert decoded.discussion_comment_id == "DIC_kwDOExample4Cc1"
    assert decoded.kind == "discussion_comment"
    assert decoded.key == "disc_comment_abc123"


def test_trigger_from_dict_defaults_discussion_comment_id_to_none() -> None:
    payload = {
        "kind": "discussion_comment",
        "url": "https://github.com/acme/repo/discussions/12",
        "title": "Team Discussion comment from bob",
        "body": "Hello",
        "actor": "bob",
        "key": "disc_comment_legacy",
        "repo": "acme/repo",
        "number": 12,
    }

    decoded = trigger_from_dict(payload)

    assert decoded.discussion_comment_id is None
