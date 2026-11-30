"""The daemon's reminder to merge the team-setup PR (``team_setup_reminder.py``)."""

from __future__ import annotations

from sciencehands.app.team_setup_reminder import (
    REMINDER_INTERVAL_S,
    SETUP_BRANCH,
    TeamSetupReminder,
)

PR_URL = "https://github.com/o/r/pull/1"


class FakeGh:
    """Answers the two GETs the reminder makes; ``open`` and ``merged`` drive them."""

    def __init__(self, *, open=True, merged=False, fail=False):
        self.open = open
        self.merged = merged
        self.fail = fail
        self.calls: list[tuple[str, dict | None]] = []

    def get(self, path, params=None):
        self.calls.append((path, params))
        if self.fail:
            raise RuntimeError("GitHub GET failed: 502")
        if path == "/repos/o/r/pulls":
            pr = {"number": 1, "html_url": PR_URL, "base": {"ref": "main"}}
            return [pr] if self.open else []
        if path == "/repos/o/r/pulls/1":
            return {"number": 1, "merged": self.merged}
        raise AssertionError(f"unexpected GET {path}")


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _reminder(gh):
    logs: list[str] = []
    clock = Clock()
    return TeamSetupReminder(gh, "o/r", clock=clock, log=logs.append), clock, logs


def test_an_open_setup_pr_prints_the_reminder_with_its_url():
    gh = FakeGh(open=True)
    reminder, _, logs = _reminder(gh)
    reminder.check()
    assert len(logs) == 1
    assert "ACTION REQUIRED: merge the ScienceHands team setup PR" in logs[0]
    assert PR_URL in logs[0]
    assert "until it is on main" in logs[0]
    assert gh.calls[0] == (
        "/repos/o/r/pulls",
        {"head": f"o:{SETUP_BRANCH}", "state": "open", "per_page": 1},
    )


def test_no_open_pr_and_none_seen_before_prints_nothing():
    reminder, _, logs = _reminder(FakeGh(open=False))
    reminder.check()
    assert logs == []


def test_the_reminder_repeats_every_four_minutes_not_every_poll():
    assert REMINDER_INTERVAL_S == 240
    gh = FakeGh(open=True)
    reminder, clock, logs = _reminder(gh)
    reminder.maybe_check()  # first call checks right away
    clock.now += REMINDER_INTERVAL_S - 1
    reminder.maybe_check()  # too soon: no request, no output
    assert len(logs) == 1
    assert len(gh.calls) == 1
    clock.now += 1
    reminder.maybe_check()
    assert len(logs) == 2


def test_merging_the_pr_is_reported_once_and_then_it_goes_quiet():
    gh = FakeGh(open=True)
    reminder, clock, logs = _reminder(gh)
    reminder.check()
    gh.open, gh.merged = False, True
    clock.now += REMINDER_INTERVAL_S
    reminder.maybe_check()
    assert logs[-1] == "[team-setup] setup PR #1 merged; team management is now active."
    clock.now += REMINDER_INTERVAL_S
    reminder.maybe_check()
    assert len(logs) == 2


def test_closing_without_merging_says_team_management_stays_off():
    gh = FakeGh(open=True)
    reminder, _, logs = _reminder(gh)
    reminder.check()
    gh.open, gh.merged = False, False
    reminder.check()
    assert "closed without merging" in logs[-1]
    assert "Restart the daemon" in logs[-1]


def test_a_failed_lookup_is_silent_and_retried_next_interval():
    gh = FakeGh(open=True, fail=True)
    reminder, clock, logs = _reminder(gh)
    reminder.maybe_check()
    assert logs == []
    gh.fail = False
    clock.now += REMINDER_INTERVAL_S
    reminder.maybe_check()
    assert PR_URL in logs[0]
