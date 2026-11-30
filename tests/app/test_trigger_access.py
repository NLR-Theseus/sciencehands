"""Who may trigger agents: the minimum author_association policy."""

from __future__ import annotations

from typing import Any

import pytest
from requests.exceptions import ConnectionError as RequestsConnectionError

from sciencehands.app.data_models import Trigger
from sciencehands.app.trigger_access import (
    TriggerAccessPolicy,
    effective_minimum,
    rank,
)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Resp:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


class FakeGitHub:
    def __init__(self, visibility: str = "private", collaborators: set[str] = frozenset()):
        self.visibility = visibility
        self.collaborators = {c.lower() for c in collaborators}
        self.repo_reads = 0
        self.collab_checks: list[str] = []
        self.posts: list[tuple[str, dict[str, Any]]] = []
        self.collab_error = False

    def get(self, path: str, params: Any = None) -> Any:
        assert path == "/repos/o/r"
        self.repo_reads += 1
        if self.visibility == "error":
            raise RuntimeError("GitHub GET failed: 502")
        return {"visibility": self.visibility, "private": self.visibility != "public"}

    def get_raw(self, path: str, params: Any = None) -> Resp:
        login = path.rsplit("/", 1)[1]
        self.collab_checks.append(login)
        if self.collab_error:
            raise RequestsConnectionError("down")
        return Resp(204 if login.lower() in self.collaborators else 404)

    def post(self, path: str, payload: dict[str, Any]) -> Any:
        self.posts.append((path, payload))
        return {"id": 1}

    def graphql(self, query: str, variables: Any = None) -> Any:
        raise AssertionError("not used")


def trig(key: str, assoc: str | None, actor: str | None = "alice", kind: str = "mention_comment", **kw: Any) -> Trigger:
    return Trigger(
        kind=kind, url="u", title="t", body="b", actor=actor, key=key, repo="o/r",
        number=kw.pop("number", 7), author_association=assoc, **kw,
    )


def keys(triggers: list[Trigger]) -> list[str]:
    return [t.key for t in triggers]


def policy(configured: str = "CONTRIBUTOR", clock: Clock | None = None) -> TriggerAccessPolicy:
    return TriggerAccessPolicy("o/r", configured, clock=clock or Clock())


def test_ranking_and_public_floor():
    assert rank("OWNER") < rank("MEMBER") < rank("COLLABORATOR") < rank("CONTRIBUTOR") < rank("NONE")
    assert rank(None) == rank("NONE") == rank("SOMETHING_NEW")
    assert effective_minimum("CONTRIBUTOR", public=True) == "COLLABORATOR"
    assert effective_minimum("NONE", public=True) == "COLLABORATOR"
    assert effective_minimum("MEMBER", public=True) == "MEMBER"
    assert effective_minimum("CONTRIBUTOR", public=False) == "CONTRIBUTOR"


def test_private_default_admits_contributors_and_up():
    gh = FakeGitHub("private")
    batch = [trig(a, a) for a in ("OWNER", "MEMBER", "COLLABORATOR", "CONTRIBUTOR", "FIRST_TIMER", "NONE")]
    assert keys(policy().filter(batch, gh, self_login="bot")) == ["OWNER", "MEMBER", "COLLABORATOR", "CONTRIBUTOR"]


def test_public_repo_requires_collaborator_even_with_looser_setting():
    gh = FakeGitHub("public")
    batch = [trig(a, a, actor=a.lower()) for a in ("MEMBER", "COLLABORATOR", "CONTRIBUTOR", "NONE")]
    assert keys(policy("NONE").filter(batch, gh, self_login="bot")) == ["MEMBER", "COLLABORATOR"]


def test_internal_repo_is_not_public():
    gh = FakeGitHub("internal")
    assert keys(policy().filter([trig("c", "CONTRIBUTOR")], gh, self_login="bot")) == ["c"]


def test_none_on_a_private_repo_admits_anyone_without_api_calls():
    gh = FakeGitHub("private")
    assert len(policy("NONE").filter([trig("1", "NONE"), trig("2", None)], gh, self_login="bot")) == 2
    assert not gh.collab_checks


def test_hidden_org_member_is_admitted_via_collaborators_api():
    gh = FakeGitHub("public", collaborators={"alice"})
    p = policy()
    assert keys(p.filter([trig("1", "CONTRIBUTOR")], gh, self_login="bot")) == ["1"]
    assert keys(p.filter([trig("2", "NONE")], gh, self_login="bot")) == ["2"]
    assert gh.collab_checks == ["alice"]  # cached


def test_collaborator_cache_expires():
    clock = Clock()
    gh = FakeGitHub("public")
    p = policy(clock=clock)
    p.filter([trig("1", "NONE")], gh, self_login="bot")
    clock.now += 601
    p.filter([trig("2", "NONE")], gh, self_login="bot")
    assert gh.collab_checks == ["alice", "alice"]


def test_stricter_than_collaborator_skips_the_api():
    gh = FakeGitHub("private", collaborators={"alice"})
    assert policy("MEMBER").filter([trig("1", "COLLABORATOR")], gh, self_login="bot") == []
    assert not gh.collab_checks


def test_collaborator_api_failure_denies():
    gh = FakeGitHub("public")
    gh.collab_error = True
    assert policy().filter([trig("1", "NONE")], gh, self_login="bot") == []


def test_unknown_visibility_counts_as_public():
    gh = FakeGitHub("error")
    assert policy().filter([trig("1", "CONTRIBUTOR")], gh, self_login="bot") == []


def test_visibility_is_cached_for_ten_minutes():
    clock = Clock()
    gh = FakeGitHub("private")
    p = policy(clock=clock)
    p.filter([trig("1", "OWNER")], gh, self_login="bot")
    p.filter([trig("2", "OWNER")], gh, self_login="bot")
    assert gh.repo_reads == 1
    clock.now += 601
    gh.visibility = "public"
    assert p.filter([trig("3", "CONTRIBUTOR")], gh, self_login="bot") == []
    assert gh.repo_reads == 2


@pytest.mark.parametrize("actor", ["daemon:heartbeat", "coadvisor:s1", "BOT"])
def test_exempt_triggers_pass_without_api_calls(actor):
    gh = FakeGitHub("public")
    assert len(policy().filter([trig("1", None, actor=actor)], gh, self_login="bot")) == 1
    assert gh.repo_reads == 0 and not gh.collab_checks


def test_tag_push_passes_without_an_author():
    gh = FakeGitHub("public")
    tag = trig("1", None, actor=None, kind="tag_created", number=None)
    assert len(policy().filter([tag], gh, self_login="bot")) == 1
    assert gh.repo_reads == 0


@pytest.mark.parametrize("actor", [None, "", "  "])
@pytest.mark.parametrize("kind", ["discussion_comment", "mention_comment", "issue_created"])
def test_post_with_unknown_author_is_checked(actor, kind):
    """A post whose author GitHub did not return (e.g. a deleted account) is not exempt."""
    gh = FakeGitHub("private")
    assert policy("OWNER").filter([trig("1", "NONE", actor=actor, kind=kind)], gh, self_login="bot") == []
    assert not gh.collab_checks and not gh.posts
    # Its association still counts when it meets the minimum.
    assert len(policy("CONTRIBUTOR").filter([trig("2", "MEMBER", actor=actor, kind=kind)], gh, self_login="bot")) == 1


def test_advisor_daemon_checks_no_one_even_on_a_public_repo():
    from sciencehands.app.app import access_gated

    gh = FakeGitHub("public")
    polled = [trig("1", "NONE", actor="sciencehands-app[bot]"), trig("2", None, actor=None)]
    assert access_gated(lambda: polled, None, gh, self_login="advisor-human", dry_run=False)() == polled
    assert gh.repo_reads == 0 and not gh.collab_checks and not gh.posts
    # With a policy, the same poll is filtered.
    gated = access_gated(lambda: polled, policy("NONE"), gh, self_login="advisor-human", dry_run=True)
    assert gated() == []


def test_denied_mention_gets_one_reply_per_hour():
    clock = Clock()
    gh = FakeGitHub("public")
    p = policy(clock=clock)
    p.filter([trig("1", "NONE"), trig("2", "NONE")], gh, self_login="bot")
    assert len(gh.posts) == 1
    path, payload = gh.posts[0]
    assert path == "/repos/o/r/issues/7/comments"
    assert "collaborators and organization members" in payload["body"]
    clock.now += 3601
    p.filter([trig("3", "NONE")], gh, self_login="bot")
    assert len(gh.posts) == 2


def test_denied_plain_comment_is_dropped_quietly():
    gh = FakeGitHub("public")
    assert policy().filter([trig("1", "NONE", kind="issue_comment")], gh, self_login="bot") == []
    assert not gh.posts


def test_denied_issue_with_mention_gets_a_reply():
    gh = FakeGitHub("public")
    policy().filter([trig("1", "NONE", kind="issue_created", is_user_mention=True)], gh, self_login="bot")
    assert len(gh.posts) == 1


def test_dry_run_denies_without_replying():
    gh = FakeGitHub("public")
    assert policy().filter([trig("1", "NONE")], gh, self_login="bot", dry_run=True) == []
    assert not gh.posts
