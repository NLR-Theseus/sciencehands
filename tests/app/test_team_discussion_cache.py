"""The cached team-discussion number has to be re-validated, not trusted forever.

`reset-repo` opens a *new* "Team Roster and Discussion". A daemon holding the old
number keeps polling it successfully, finds nothing, and logs nothing — so every
`@sciencehands` in the real discussion is ignored with no sign of a problem. This
is the failure that looked like "triggers are not being picked up".
"""

from datetime import datetime, timedelta, timezone

import pytest

from sciencehands.app import app


class FakeGitHub:
    """Records GraphQL calls and answers them from a scripted repo state.

    ``discussions`` maps number -> title, newest last, mirroring the real query's
    UPDATED_AT-descending order once reversed.
    """

    def __init__(self, discussions, *, raises=False):
        self.discussions = discussions
        self.raises = raises
        self.calls = []

    def graphql(self, query, variables):
        self.calls.append(variables)
        if self.raises:
            # What the real client does when a discussion is missing, too: the
            # GraphQL NOT_FOUND comes back as an exception, indistinguishable
            # from a transport failure at this layer.
            raise RuntimeError("network")
        nodes = [
            {"id": f"D_{n}", "number": n, "title": t}
            for n, t in sorted(self.discussions.items(), reverse=True)
        ]
        return {"repository": {"discussions": {"nodes": nodes}}}


def _state(number=None, checked_at=None):
    return {
        "team_discussion_id": f"D_{number}" if number else None,
        "team_discussion_number": number,
        "team_discussion_checked_at": checked_at,
        "seen": {},
        "watermarks": {},
    }


def _ago(seconds):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


TITLE = app.TEAM_DISCUSSION_TITLE


def test_a_stale_number_is_detected_and_replaced(capsys):
    """The exact bug: cache says #335, the real discussion is #349."""
    gh = FakeGitHub({335: "Some old thread", 349: TITLE})
    state = _state(335, checked_at=_ago(app.DISCUSSION_RECHECK_SECONDS + 1))

    found = app._find_team_discussion(gh, "owner/repo", state)

    assert found == {"id": "D_349", "number": 349}
    assert state["team_discussion_number"] == 349
    assert "re-scaffolded" in capsys.readouterr().out, "the heal must be visible"


def test_a_still_current_number_is_kept_quietly(capsys):
    gh = FakeGitHub({335: TITLE})
    state = _state(335, checked_at=_ago(app.DISCUSSION_RECHECK_SECONDS + 1))

    found = app._find_team_discussion(gh, "owner/repo", state)

    assert found == {"id": "D_335", "number": 335}
    assert capsys.readouterr().out == "", "nothing changed, so say nothing"


def test_the_check_is_rate_limited(capsys):
    """Re-checking on every 10s poll would spend a call a poll on something
    that changes when a repo is re-scaffolded and never otherwise."""
    gh = FakeGitHub({335: TITLE})
    state = _state(335, checked_at=_ago(5))

    found = app._find_team_discussion(gh, "owner/repo", state)

    assert found == {"id": "D_335", "number": 335}
    assert gh.calls == [], "inside the window, no call at all"


def test_a_never_checked_cache_is_checked_immediately(capsys):
    """State written before this existed has no timestamp — and is exactly the
    state most likely to be stale."""
    gh = FakeGitHub({335: "Some old thread", 349: TITLE})
    state = _state(335, checked_at=None)

    assert app._find_team_discussion(gh, "owner/repo", state)["number"] == 349


def test_a_network_error_keeps_the_cache(capsys):
    """A blip is not evidence the cache is wrong; going dark on every failure
    would turn a transient outage into a silent stoppage."""
    gh = FakeGitHub({335: TITLE}, raises=True)
    state = _state(335, checked_at=_ago(app.DISCUSSION_RECHECK_SECONDS + 1))

    assert app._find_team_discussion(gh, "owner/repo", state)["number"] == 335


def test_a_deleted_discussion_with_a_replacement_heals(capsys):
    """The real failure: #335 was deleted and #354 replaced it.

    A probe of the cached number cannot see this — GitHub answers NOT_FOUND as an
    error, which is indistinguishable from a network failure, so the probe kept
    the dead number and every @-mention was swallowed.
    """
    gh = FakeGitHub({354: TITLE})  # 335 no longer exists at all
    state = _state(335, checked_at=_ago(app.DISCUSSION_RECHECK_SECONDS + 1))

    found = app._find_team_discussion(gh, "owner/repo", state)

    assert found["number"] == 354
    assert "moved #335 -> #354" in capsys.readouterr().out


def test_the_newest_wins_when_several_share_the_title(capsys):
    """Re-scaffolding can leave more than one; the most recently updated is live."""
    gh = FakeGitHub({335: TITLE, 349: TITLE, 354: TITLE})
    state = _state(335, checked_at=_ago(app.DISCUSSION_RECHECK_SECONDS + 1))

    assert app._find_team_discussion(gh, "owner/repo", state)["number"] == 354


def test_no_discussion_left_clears_the_cache(capsys):
    gh = FakeGitHub({1: "Unrelated"})
    state = _state(335, checked_at=_ago(app.DISCUSSION_RECHECK_SECONDS + 1))

    assert app._find_team_discussion(gh, "owner/repo", state) is None
    assert state["team_discussion_number"] is None, (
        "a replacement must be picked up as soon as it is created"
    )


def test_an_empty_cache_searches_and_records_when_it_checked(capsys):
    gh = FakeGitHub({349: TITLE})
    state = _state(None)

    found = app._find_team_discussion(gh, "owner/repo", state)

    assert found["number"] == 349
    assert state["team_discussion_checked_at"], (
        "without a timestamp the next call re-checks immediately, defeating the window"
    )


def test_no_matching_discussion_returns_none(capsys):
    gh = FakeGitHub({1: "Unrelated"})

    assert app._find_team_discussion(gh, "owner/repo", _state(None)) is None


def test_a_failed_poll_rechecks_the_number_on_the_next_poll(capsys):
    """A dead number is not trusted for the rest of the recheck window.

    `reset-repo` deletes the discussion the daemon may have just checked.
    """
    state = _state(335, checked_at=_ago(5))

    assert app.poll_team_discussion_comments(
        FakeGitHub({354: TITLE}, raises=True), "owner/repo", "bot", state
    ) == []

    found = app._find_team_discussion(FakeGitHub({354: TITLE}), "owner/repo", state)
    assert found["number"] == 354
