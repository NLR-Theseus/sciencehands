"""Per-user trigger rate limit applied to newly polled GitHub triggers."""

from __future__ import annotations

from typing import Any

import pytest
from requests.exceptions import ConnectionError as RequestsConnectionError

from sciencehands import settings
from sciencehands.app.data_models import Trigger
from sciencehands.app.trigger_rate_limit import TriggerRateLimiter, limited_actor


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class FakeGitHub:
    def __init__(self, fail: bool = False) -> None:
        self.posts: list[tuple[str, dict[str, Any]]] = []
        self.graphql_calls: list[tuple[str, dict[str, Any]]] = []
        self.fail = fail

    def post(self, path: str, payload: dict[str, Any]) -> Any:
        if self.fail:
            raise RequestsConnectionError("down")
        self.posts.append((path, payload))
        return {"id": len(self.posts)}

    def graphql(self, query: str, variables: dict[str, Any] | None = None) -> Any:
        self.graphql_calls.append((query, variables or {}))
        if "addDiscussionComment" in query:
            return {"addDiscussionComment": {"comment": {"id": "DC_new"}}}
        return {"node": {"discussion": {"id": "D_1"}}}


def trig(key: str, actor: str | None = "alice", kind: str = "mention_comment", **kw: Any) -> Trigger:
    return Trigger(
        kind=kind, url="u", title="t", body="@sciencehands hi", actor=actor,
        key=key, repo="o/r", number=kw.pop("number", 7), **kw,
    )


def keys(triggers: list[Trigger]) -> list[str]:
    return [t.key for t in triggers]


def test_admits_five_per_user_then_drops_and_replies_once():
    clock, gh = Clock(), FakeGitHub()
    limiter = TriggerRateLimiter(5, clock=clock)
    kept = limiter.filter([trig(str(i)) for i in range(8)], gh, self_login="bot[bot]")
    assert keys(kept) == ["0", "1", "2", "3", "4"]
    assert len(gh.posts) == 1
    path, payload = gh.posts[0]
    assert path == "/repos/o/r/issues/7/comments"
    assert "rate limit reached" in payload["body"]
    assert "5 requests per 60 seconds" in payload["body"]


def test_users_are_counted_separately_and_case_insensitively():
    limiter = TriggerRateLimiter(2, clock=Clock())
    batch = [trig("a1", "Alice"), trig("a2", "alice"), trig("b1", "bob"), trig("a3", "ALICE")]
    assert keys(limiter.filter(batch, FakeGitHub(), self_login="bot")) == ["a1", "a2", "b1"]


def test_window_slides():
    clock, gh = Clock(), FakeGitHub()
    limiter = TriggerRateLimiter(2, clock=clock)
    assert keys(limiter.filter([trig("1"), trig("2")], gh, self_login="bot")) == ["1", "2"]
    clock.now += 30
    assert keys(limiter.filter([trig("3")], gh, self_login="bot")) == []
    clock.now += 30  # the first two are now 60s old
    assert keys(limiter.filter([trig("4"), trig("5"), trig("6")], gh, self_login="bot")) == ["4", "5"]


def test_dropped_triggers_do_not_extend_the_window():
    clock = Clock()
    limiter = TriggerRateLimiter(1, clock=clock)
    gh = FakeGitHub()
    assert keys(limiter.filter([trig("1")], gh, self_login="bot")) == ["1"]
    for i in range(5):
        clock.now += 10
        limiter.filter([trig(f"spam{i}")], gh, self_login="bot")
    clock.now += 10  # 60s after the only admitted trigger
    assert keys(limiter.filter([trig("2")], gh, self_login="bot")) == ["2"]


def test_notice_at_most_once_per_window():
    clock, gh = Clock(), FakeGitHub()
    limiter = TriggerRateLimiter(1, clock=clock)
    limiter.filter([trig("1"), trig("2"), trig("3")], gh, self_login="bot")
    clock.now += 20
    limiter.filter([trig("4")], gh, self_login="bot")
    assert len(gh.posts) == 1
    clock.now += 41  # a new window: one admitted, one over the limit
    assert keys(limiter.filter([trig("5"), trig("6")], gh, self_login="bot")) == ["5"]
    assert len(gh.posts) == 2


@pytest.mark.parametrize(
    "actor", [None, "", "daemon:heartbeat", "coadvisor:sess-1", "cosolver:sess-2", "daemon:resume"],
)
def test_internal_and_actorless_triggers_are_not_limited(actor):
    assert limited_actor(trig("k", actor)) is None
    limiter = TriggerRateLimiter(1, clock=Clock())
    batch = [trig(str(i), actor) for i in range(4)]
    assert keys(limiter.filter(batch, FakeGitHub(), self_login="bot")) == ["0", "1", "2", "3"]


def test_own_bot_is_not_limited():
    limiter = TriggerRateLimiter(1, clock=Clock())
    batch = [trig(str(i), "SH-Bot[bot]") for i in range(3)]
    assert len(limiter.filter(batch, FakeGitHub(), self_login="sh-bot[bot]")) == 3


def test_zero_turns_the_limit_off():
    limiter = TriggerRateLimiter(0, clock=Clock())
    gh = FakeGitHub()
    assert len(limiter.filter([trig(str(i)) for i in range(20)], gh, self_login="bot")) == 20
    assert not gh.posts


def test_dry_run_drops_without_replying():
    limiter = TriggerRateLimiter(1, clock=Clock())
    gh = FakeGitHub()
    assert keys(limiter.filter([trig("1"), trig("2")], gh, self_login="bot", dry_run=True)) == ["1"]
    assert not gh.posts


def test_reply_goes_to_review_thread():
    limiter = TriggerRateLimiter(1, clock=Clock())
    gh = FakeGitHub()
    limiter.filter(
        [trig("1", kind="pr_comment"), trig("2", kind="pr_comment", review_comment_id=99)],
        gh, self_login="bot",
    )
    assert gh.posts[0][0] == "/repos/o/r/pulls/7/comments/99/replies"


def test_reply_goes_to_discussion_thread():
    limiter = TriggerRateLimiter(1, clock=Clock())
    gh = FakeGitHub()
    batch = [
        trig(str(i), kind="discussion_comment", discussion_comment_id="DC_parent")
        for i in range(2)
    ]
    limiter.filter(batch, gh, self_login="bot")
    assert not gh.posts
    mutation = [v for q, v in gh.graphql_calls if "addDiscussionComment" in q]
    assert mutation == [{"id": "D_1", "parent": "DC_parent", "body": mutation[0]["body"]}]


def test_failed_reply_still_drops_the_trigger():
    limiter = TriggerRateLimiter(1, clock=Clock())
    kept = limiter.filter([trig("1"), trig("2")], FakeGitHub(fail=True), self_login="bot")
    assert keys(kept) == ["1"]


def test_setting_defaults_to_five_and_accepts_zero(monkeypatch):
    monkeypatch.delenv("SCIENCEHANDS_TRIGGER_RATE_LIMIT", raising=False)
    assert settings.numeric_env("SCIENCEHANDS_TRIGGER_RATE_LIMIT") == 5
    monkeypatch.setenv("SCIENCEHANDS_TRIGGER_RATE_LIMIT", "0")
    assert settings.numeric_env("SCIENCEHANDS_TRIGGER_RATE_LIMIT") == 0
    monkeypatch.setenv("SCIENCEHANDS_TRIGGER_RATE_LIMIT", "-1")
    with pytest.raises(ValueError, match="SCIENCEHANDS_TRIGGER_RATE_LIMIT"):
        settings.numeric_env("SCIENCEHANDS_TRIGGER_RATE_LIMIT")


def test_notice_carries_the_automated_notice_marker():
    limiter = TriggerRateLimiter(1, clock=Clock())
    gh = FakeGitHub()
    limiter.filter([trig("1"), trig("2")], gh, self_login="bot")
    assert "<!-- sciencehands:notice:rate-limit -->" in gh.posts[0][1]["body"]


def test_a_failing_poller_leaves_only_counted_triggers_to_spool():
    # The daemon spools whatever was collected when a poller raises, and replays
    # it uncounted next cycle. So a burst from an earlier poller must already be
    # capped and counted by then, or the whole burst gets through.
    limiter = TriggerRateLimiter(5, clock=Clock())
    gh = FakeGitHub()

    def broken() -> list[Trigger]:
        raise RuntimeError("GitHub is down")

    collected: list[Trigger] = []
    with pytest.raises(RuntimeError):
        limiter.collect(
            collected, [lambda: [trig(str(i)) for i in range(7)], broken], gh, self_login="bot",
        )
    assert keys(collected) == ["0", "1", "2", "3", "4"]
    # Those five used up alice's window: her next trigger is dropped.
    assert limiter.filter([trig("7")], gh, self_login="bot") == []


def test_collect_counts_across_pollers():
    limiter = TriggerRateLimiter(2, clock=Clock())
    collected: list[Trigger] = []
    limiter.collect(
        collected, [lambda: [trig("a")], lambda: [trig("b"), trig("c")]], FakeGitHub(),
        self_login="bot",
    )
    assert keys(collected) == ["a", "b"]
