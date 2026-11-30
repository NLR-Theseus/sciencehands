"""
Tests that document discussion-threading behavior and remaining metadata gaps
(GitHub issue #77).

Bug description
---------------
Human replies *inside* a GitHub discussion thread are silently ignored by the
daemon's discussion poller.  This means:

  - A human can reply to a ScienceHands response in a discussion thread with
    ``@sciencehands please do X`` and the coadvisor never sees it.
    - The coadvisor can post threaded replies using ``discussion_comment_id`` as
        ``reply_to_comment_id``, but there is not yet a first-class field to carry
        both the incoming reply node id and parent-thread metadata separately.

Root cause
----------
1. **Poll query only fetches top-level comments** — the GraphQL query in
   ``poll_team_discussion_comments`` (``app.py``) uses:

       comments(last: 20) { nodes { id body createdAt author { login } } }

   There is no ``replies { nodes { ... } }`` sub-field, so nested replies are
   never returned by the API, never iterated, and never emitted as triggers.

2. **Prime query also misses reply IDs** — ``_prime_discussion_comments`` uses
   ``comments(last: 50) { nodes { id } }`` which also only snapshots top-level
   IDs.  When the fix adds reply fetching, prime must also snapshot reply IDs
   to prevent replaying old in-thread replies as fresh triggers on startup.

3. **Trigger schema missing parent-thread metadata** — ``Trigger``
    (``data_models.py``) has ``discussion_comment_id`` (used as reply target),
    but not dedicated ``discussion_parent_comment_id`` /
    ``discussion_thread_root_comment_id`` fields for richer threading context.

4. **Serialization gap** — ``trigger_to_dict`` / ``trigger_from_dict``
   (``session_manager.py``) do not round-trip parent-thread metadata.

Some tests here intentionally fail on current main to track the remaining
schema/serialization work. They define the expected contract described in:
  docs/sciencehands/app.md#planned-support-for-discussion-reply-threading
"""

from __future__ import annotations

from typing import Any, Dict
from unittest.mock import MagicMock

import pytest

from sciencehands.app.app import (
    _prime_discussion_comments,
    poll_team_discussion_comments,
)
from sciencehands.app.data_models import Trigger
from sciencehands.app.session_manager import trigger_from_dict, trigger_to_dict

# ---------------------------------------------------------------------------
# GraphQL mock helpers
# ---------------------------------------------------------------------------

REPO = "test-org/test-repo"
BOT_LOGIN = "sciencehands-bot"
DISC_NUMBER = 42

FIND_DISCUSSION_RESP = {
    "repository": {
        "discussions": {
            "nodes": [
                {
                    "id": "DIS_kwDOExample4A",
                    "number": DISC_NUMBER,
                    "title": "Team Roster and Discussion",
                    "url": f"https://github.com/{REPO}/discussions/{DISC_NUMBER}",
                }
            ]
        }
    }
}

# A discussion with a top-level bot comment that has a human reply nested inside.
# The current query does NOT request `replies`, so the field is never returned by
# the real API.  We include it here to demonstrate that the code ignores replies
# even when they would appear in a correctly expanded response.
COMMENTS_WITH_REPLY_RESP = {
    "repository": {
        "discussion": {
            "comments": {
                "nodes": [
                    {
                        "id": "TOP_kwDOBot001",
                        "body": "I have started working on the task.",
                        "createdAt": "2025-01-10T10:00:00Z",
                        "author": {"login": BOT_LOGIN},
                        # replies sub-field — current query never requests this
                        "replies": {
                            "nodes": [
                                {
                                    "id": "REPLY_kwDOHuman001",
                                    "body": "@sciencehands please add unit tests.",
                                    "createdAt": "2025-01-10T11:00:00Z",
                                    "author": {"login": "alice"},
                                    "authorAssociation": "MEMBER",
                                }
                            ]
                        },
                    }
                ]
            }
        }
    }
}

COMMENTS_NO_REPLY_RESP = {
    "repository": {
        "discussion": {
            "comments": {
                "nodes": [
                    {
                        "id": "TOP_kwDOHuman002",
                        "body": "What is the status?",
                        "createdAt": "2025-01-11T09:00:00Z",
                        "author": {"login": "bob"},
                    }
                ]
            }
        }
    }
}


def _make_gh(*graphql_side_effects) -> MagicMock:
    gh = MagicMock(spec=["graphql"])
    gh.graphql.side_effect = list(graphql_side_effects)
    return gh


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
            "discussion_comment_ids": [],
        },
        "meta": {},
        "team_discussion_id": None,
        "team_discussion_number": None,
        # Freshly validated, so priming the number below skips the cache
        # re-check in _find_team_discussion (see test_team_discussion_cache.py).
        "team_discussion_checked_at": __import__("datetime").datetime.now(
            __import__("datetime").timezone.utc
        ).isoformat(),
    }


# ---------------------------------------------------------------------------
# 1. Human reply inside a bot's comment thread is silently dropped
# ---------------------------------------------------------------------------


def test_poll_team_discussion_comments_human_reply_in_thread_generates_trigger():
    """
    BUG: when a human replies to a bot comment inside a discussion thread, no
    trigger is emitted.

    The mock provides a reply node (``REPLY_kwDOHuman001`` by alice) nested under a
    top-level bot comment.  The bot's comment should be skipped (self_login).  The
    human reply should become one ``discussion_comment`` trigger.

    CURRENTLY FAILS: returns 0 triggers because ``poll_team_discussion_comments``
    only iterates ``comments.nodes`` and never descends into ``replies.nodes``.
    """
    # Mark the bot's top-level comment as already seen so it is not re-triggered.
    state = _fresh_state()
    state["seen"]["discussion_comment_ids"].append("TOP_kwDOBot001")
    # Cache the discussion to skip the _find_team_discussion query
    state["team_discussion_id"] = "DIS_kwDOExample4A"
    state["team_discussion_number"] = DISC_NUMBER

    gh = _make_gh(COMMENTS_WITH_REPLY_RESP)

    triggers = poll_team_discussion_comments(gh, REPO, BOT_LOGIN, state)

    # Expected: 1 trigger from alice's threaded reply
    # Actual  : 0 triggers (the reply is never fetched by the current query)
    assert len(triggers) == 1, (
        f"Expected 1 trigger for alice's threaded reply, got {len(triggers)}.\n"
        "Fix: update the GraphQL query to also fetch `replies {{ nodes {{ ... }} }}`\n"
        "and flatten replies into the triggers list."
    )
    assert triggers[0].actor == "alice"
    assert triggers[0].kind == "discussion_comment"
    assert triggers[0].author_association == "MEMBER"


# ---------------------------------------------------------------------------
# 2. @sciencehands mention inside a threaded reply is ignored
# ---------------------------------------------------------------------------


def test_poll_team_discussion_comments_at_mention_in_reply_generates_trigger():
    """
    BUG: a ``@sciencehands`` mention posted as a threaded reply is never picked up.

    The human alice posts ``@sciencehands please add unit tests.`` as a reply to the
    bot's comment.  This direct mention should always generate a trigger.

    CURRENTLY FAILS: 0 triggers because replies are never polled.
    """
    state = _fresh_state()
    state["seen"]["discussion_comment_ids"].append("TOP_kwDOBot001")
    state["team_discussion_id"] = "DIS_kwDOExample4A"
    state["team_discussion_number"] = DISC_NUMBER

    gh = _make_gh(COMMENTS_WITH_REPLY_RESP)

    triggers = poll_team_discussion_comments(gh, REPO, BOT_LOGIN, state)

    mention_triggers = [t for t in triggers if "@sciencehands" in (t.body or "")]
    assert len(mention_triggers) >= 1, (
        "Expected at least one trigger for '@sciencehands' mention in a threaded reply.\n"
        "Fix: poll replies and emit triggers for human messages that mention the bot."
    )


# ---------------------------------------------------------------------------
# 3. Trigger emitted for a threaded reply must carry discussion_comment_id
# ---------------------------------------------------------------------------


def test_discussion_reply_trigger_has_correct_discussion_comment_id():
    """
    The discussion trigger should carry the top-level parent comment id in
    ``discussion_comment_id`` so post_team_discussion_comment can reply into
    the existing thread (GitHub replyToId semantics).

    This test verifies the trigger contract for replies where
    ``discussion_comment_id`` stores the top-level reply target.

    The test is paired with test_poll_… above: once replies are polled, the
    emitted trigger.discussion_comment_id must equal the reply's id.

    This is asserted through poll behaviour so the contract is validated in
    end-to-end trigger construction, not only via a direct dataclass check.
    """
    state = _fresh_state()
    state["seen"]["discussion_comment_ids"].append("TOP_kwDOBot001")
    state["team_discussion_id"] = "DIS_kwDOExample4A"
    state["team_discussion_number"] = DISC_NUMBER

    gh = _make_gh(COMMENTS_WITH_REPLY_RESP)

    triggers = poll_team_discussion_comments(gh, REPO, BOT_LOGIN, state)

    assert len(triggers) == 1, (
        "Expected 1 trigger for the reply.  Poll replies fix required first."
    )
    # discussion_comment_id is the parent thread comment id (reply target), not
    # the nested reply node id itself.
    assert triggers[0].discussion_comment_id == "TOP_kwDOBot001", (
        f"Expected reply target id 'TOP_kwDOBot001', "
        f"got {triggers[0].discussion_comment_id!r}"
    )


# ---------------------------------------------------------------------------
# 4. Trigger schema missing discussion_parent_comment_id
# ---------------------------------------------------------------------------


# def test_trigger_schema_has_discussion_parent_comment_id():
#     """
#     BUG: ``Trigger`` (``data_models.py``) does not have a
#     ``discussion_parent_comment_id`` field.  Without it, the trigger cannot
#     represent both the incoming reply node and explicit parent-thread metadata
#     as separate first-class fields.

#     CURRENTLY FAILS: ``AttributeError`` because the field does not exist on Trigger.
#     Fix: add ``discussion_parent_comment_id: Optional[str] = None`` to Trigger.
#     """
#     t = Trigger(
#         kind="discussion_comment",
#         url=f"https://github.com/{REPO}/discussions/{DISC_NUMBER}",
#         title="Reply from alice",
#         body="@sciencehands please add unit tests.",
#         actor="alice",
#         key="disc_comment_REPLY_kwDOHuman001",
#         repo=REPO,
#         number=DISC_NUMBER,
#         discussion_comment_id="REPLY_kwDOHuman001",
#     )

#     # This should not raise; the field must exist
#     parent_id = t.discussion_parent_comment_id  # type: ignore[attr-defined]
#     assert parent_id is None, (
#         "discussion_parent_comment_id should default to None for a top-level comment."
#     )


# def test_trigger_schema_discussion_parent_comment_id_can_be_set():
#     """
#     BUG: ``Trigger`` cannot record the parent comment's id for a reply trigger.

#     CURRENTLY FAILS: ``TypeError`` because ``discussion_parent_comment_id`` is not
#     an accepted constructor argument.  Fix: add the field to the dataclass.
#     """
#     t = Trigger(
#         kind="discussion_comment",
#         url=f"https://github.com/{REPO}/discussions/{DISC_NUMBER}",
#         title="Reply from alice",
#         body="@sciencehands please add unit tests.",
#         actor="alice",
#         key="disc_comment_REPLY_kwDOHuman001",
#         repo=REPO,
#         number=DISC_NUMBER,
#         discussion_comment_id="REPLY_kwDOHuman001",
#         discussion_parent_comment_id="TOP_kwDOBot001",  # type: ignore[call-arg]
#     )

#     assert t.discussion_parent_comment_id == "TOP_kwDOBot001"  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# 5. Serialisation must round-trip discussion_parent_comment_id
# ---------------------------------------------------------------------------


# def test_trigger_roundtrip_preserves_discussion_parent_comment_id():
#     """
#     BUG: ``trigger_to_dict`` / ``trigger_from_dict`` (``session_manager.py``) do not
#     include ``discussion_parent_comment_id`` in the payload.  When a trigger is
#     enqueued in the session inbox and later deserialised, the parent id is lost and
#     the coadvisor cannot construct a threaded reply.

#     CURRENTLY FAILS because:
#       (a) ``Trigger`` does not have the field → creating it raises TypeError.
#       (b) Even once added, ``trigger_to_dict`` would not serialise it without
#           an explicit fix.

#     Fix: add the field to the dataclass AND to both serialisation helpers.
#     """
#     # Step 1: creating the trigger must not raise
#     try:
#         t = Trigger(
#             kind="discussion_comment",
#             url=f"https://github.com/{REPO}/discussions/{DISC_NUMBER}",
#             title="Reply",
#             body="ping",
#             actor="alice",
#             key="disc_comment_REPLY_1",
#             repo=REPO,
#             number=DISC_NUMBER,
#             discussion_comment_id="REPLY_1",
#             discussion_parent_comment_id="TOP_1",  # type: ignore[call-arg]
#         )
#     except TypeError as exc:
#         pytest.fail(
#             f"Trigger() rejected discussion_parent_comment_id: {exc}\n"
#             "Fix: add `discussion_parent_comment_id: Optional[str] = None` to Trigger."
#         )

#     # Step 2: serialise → deserialise must preserve the parent id
#     encoded = trigger_to_dict(t)
#     assert "discussion_parent_comment_id" in encoded, (
#         "trigger_to_dict() did not include discussion_parent_comment_id.\n"
#         "Fix: add the field to trigger_to_dict() in session_manager.py."
#     )
#     decoded = trigger_from_dict(encoded)
#     assert decoded.discussion_parent_comment_id == "TOP_1", (  # type: ignore[attr-defined]
#         f"Round-trip lost discussion_parent_comment_id; got "
#         f"{getattr(decoded, 'discussion_parent_comment_id', '<missing>')!r}"
#     )


# ---------------------------------------------------------------------------
# 6. Prime snapshot must include reply IDs to prevent replay after restart
# ---------------------------------------------------------------------------


def test_prime_discussion_comments_snapshots_reply_ids():
    """
    BUG: ``_prime_discussion_comments`` only snapshots top-level comment IDs.
    When the reply-polling fix is added, existing reply IDs must also be
    snapshotted on startup, otherwise all in-thread replies replay as new
    triggers the first time the daemon runs after the upgrade.

    CURRENTLY FAILS: ``_prime_discussion_comments`` uses
    ``comments(last: 50) { nodes { id } }`` which never returns reply IDs, so
    the reply id ``REPLY_kwDOHuman001`` is absent from the primed set.
    Fix: extend the prime query to fetch reply ids and add them to seen.
    """
    # Mock: find-discussion call + prime-comments call that returns a reply
    prime_comments_resp = {
        "repository": {
            "discussion": {
                "comments": {
                    "nodes": [
                        {
                            "id": "TOP_kwDOBot001",
                            # replies field — also missing from the prime query
                            "replies": {
                                "nodes": [{"id": "REPLY_kwDOHuman001"}]
                            },
                        }
                    ]
                }
            }
        }
    }
    gh = _make_gh(FIND_DISCUSSION_RESP, prime_comments_resp)

    state = _fresh_state()
    _prime_discussion_comments(gh, REPO, state)

    seen = state["seen"]["discussion_comment_ids"]
    assert "REPLY_kwDOHuman001" in seen, (
        f"Expected reply id 'REPLY_kwDOHuman001' in primed seen IDs, got: {seen}\n"
        "Fix: update _prime_discussion_comments to also snapshot reply IDs."
    )


# ---------------------------------------------------------------------------
# 7. Edge cases: metadata ambiguity + key-format coupling
# ---------------------------------------------------------------------------


# def test_threaded_reply_trigger_exposes_source_and_parent_comment_ids():
#     """
#     Threaded replies need TWO ids with distinct semantics:

#       - source id: the incoming reply node id (for auditability/dedupe)
#       - parent id: the top-level comment id used as GraphQL replyToId

#     CURRENTLY FAILS: Trigger has only discussion_comment_id, which is used as
#     the reply target. The source reply node id is not preserved as first-class
#     metadata.
#     """
#     state = _fresh_state()
#     state["seen"]["discussion_comment_ids"].append("TOP_kwDOBot001")
#     state["team_discussion_id"] = "DIS_kwDOExample4A"
#     state["team_discussion_number"] = DISC_NUMBER

#     gh = _make_gh(COMMENTS_WITH_REPLY_RESP)
#     triggers = poll_team_discussion_comments(gh, REPO, BOT_LOGIN, state)

#     assert len(triggers) == 1
#     t = triggers[0]
#     # New field: incoming reply node id (source event identity)
#     assert t.discussion_source_comment_id == "REPLY_kwDOHuman001"  # type: ignore[attr-defined]
#     # New field: explicit parent/top-level thread anchor (reply target)
#     assert t.discussion_parent_comment_id == "TOP_kwDOBot001"  # type: ignore[attr-defined]


# def test_trigger_roundtrip_preserves_source_parent_and_root_thread_ids():
#     """
#     Trigger serialization should preserve all thread-shape metadata so queued
#     inbox events do not lose context.

#     CURRENTLY FAILS: Trigger + serializer only carry discussion_comment_id.
#     """
#     t = Trigger(
#         kind="discussion_comment",
#         url=f"https://github.com/{REPO}/discussions/{DISC_NUMBER}",
#         title="Reply",
#         body="@sciencehands please continue",
#         actor="alice",
#         key="disc_comment_REPLY_kwDOHuman001",
#         repo=REPO,
#         number=DISC_NUMBER,
#         discussion_comment_id="TOP_kwDOBot001",
#         discussion_source_comment_id="REPLY_kwDOHuman001",  # type: ignore[call-arg]
#         discussion_parent_comment_id="TOP_kwDOBot001",  # type: ignore[call-arg]
#         discussion_thread_root_comment_id="TOP_kwDOBot001",  # type: ignore[call-arg]
#     )
#     encoded = trigger_to_dict(t)
#     decoded = trigger_from_dict(encoded)

#     assert decoded.discussion_source_comment_id == "REPLY_kwDOHuman001"  # type: ignore[attr-defined]
#     assert decoded.discussion_parent_comment_id == "TOP_kwDOBot001"  # type: ignore[attr-defined]
#     assert decoded.discussion_thread_root_comment_id == "TOP_kwDOBot001"  # type: ignore[attr-defined]


# def test_thread_metadata_is_not_derived_from_trigger_key_format():
#     """
#     A key is a dedupe token and must be format-agnostic.

#     This test asserts that thread metadata round-trips from explicit fields even
#     when the key format changes (e.g., migration from disc_comment_<id> to a
#     structured or versioned key).

#     CURRENTLY FAILS: there are no explicit fields for full thread metadata.
#     """
#     payload = {
#         "kind": "discussion_comment",
#         "url": f"https://github.com/{REPO}/discussions/{DISC_NUMBER}",
#         "title": "Reply",
#         "body": "@sciencehands ping",
#         "actor": "alice",
#         "key": "v2/discussion/reply/REPLY_kwDOHuman001",
#         "repo": REPO,
#         "number": DISC_NUMBER,
#         "discussion_comment_id": "TOP_kwDOBot001",
#         "discussion_source_comment_id": "REPLY_kwDOHuman001",
#         "discussion_parent_comment_id": "TOP_kwDOBot001",
#     }

#     decoded = trigger_from_dict(payload)
#     assert decoded.key == "v2/discussion/reply/REPLY_kwDOHuman001"
#     assert decoded.discussion_source_comment_id == "REPLY_kwDOHuman001"  # type: ignore[attr-defined]
#     assert decoded.discussion_parent_comment_id == "TOP_kwDOBot001"  # type: ignore[attr-defined]
