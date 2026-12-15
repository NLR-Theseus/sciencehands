"""Who may trigger agents: write access, or a looser opt-in."""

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
    def __init__(self, status_code: int, body: Any = None) -> None:
        self.status_code = status_code
        self._body = body

    def json(self) -> Any:
        return self._body


class FakeGitHub:
    """``permissions`` maps a login to what the permission API reports; others get 404."""

    def __init__(self, visibility: str = "private", permissions: dict[str, str] | None = None):
        self.visibility = visibility
        self.permissions = {k.lower(): v for k, v in (permissions or {}).items()}
        self.repo_reads = 0
        self.permission_checks: list[str] = []
        self.posts: list[tuple[str, dict[str, Any]]] = []
        self.permission_error = False
        self.permission_status: int | None = None

    def get(self, path: str, params: Any = None) -> Any:
        assert path == "/repos/o/r"
        self.repo_reads += 1
        if self.visibility == "error":
            raise RuntimeError("GitHub GET failed: 502")
        return {"visibility": self.visibility, "private": self.visibility != "public"}

    def get_raw(self, path: str, params: Any = None) -> Resp:
        prefix, login, tail = path.rsplit("/", 2)
        assert prefix == "/repos/o/r/collaborators" and tail == "permission", path
        self.permission_checks.append(login)
        if self.permission_error:
            raise RequestsConnectionError("down")
        if self.permission_status is not None:
            return Resp(self.permission_status)
        if login.lower() not in self.permissions:
            return Resp(404, {"message": "Not Found"})
        return Resp(200, {"permission": self.permissions[login.lower()], "role_name": "x"})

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


def test_private_default_admits_owner_contributors_and_writers():
    gh = FakeGitHub("private", {"member": "write", "collaborator": "admin"})
    batch = [
        trig(a, a, actor=a.lower())
        for a in ("OWNER", "MEMBER", "COLLABORATOR", "CONTRIBUTOR", "FIRST_TIMER", "NONE")
    ]
    assert keys(policy().filter(batch, gh, self_login="bot")) == ["OWNER", "MEMBER", "COLLABORATOR", "CONTRIBUTOR"]
    # OWNER and CONTRIBUTOR pass on their association alone.
    assert sorted(gh.permission_checks) == ["collaborator", "first_timer", "member", "none"]


@pytest.mark.parametrize("assoc", ["MEMBER", "COLLABORATOR"])
@pytest.mark.parametrize("perm", ["read", "none"])
def test_member_or_collaborator_without_write_is_denied(assoc, perm):
    gh = FakeGitHub("private", {"alice": perm})
    assert policy().filter([trig("1", assoc)], gh, self_login="bot") == []
    assert policy("COLLABORATOR").filter([trig("2", assoc)], gh, self_login="bot") == []


def test_public_repo_requires_write_access_even_with_looser_setting():
    gh = FakeGitHub("public", {"member": "write", "collaborator": "write", "contributor": "read"})
    batch = [trig(a, a, actor=a.lower()) for a in ("MEMBER", "COLLABORATOR", "CONTRIBUTOR", "NONE")]
    assert keys(policy("NONE").filter(batch, gh, self_login="bot")) == ["MEMBER", "COLLABORATOR"]


def test_internal_repo_is_not_public():
    gh = FakeGitHub("internal")
    assert keys(policy().filter([trig("c", "CONTRIBUTOR")], gh, self_login="bot")) == ["c"]


def test_none_on_a_private_repo_admits_anyone_without_api_calls():
    gh = FakeGitHub("private")
    assert len(policy("NONE").filter([trig("1", "NONE"), trig("2", None)], gh, self_login="bot")) == 2
    assert not gh.permission_checks


@pytest.mark.parametrize("perm", ["write", "admin"])
def test_org_member_with_write_but_not_a_collaborator_is_admitted(perm):
    """Write access from the org's base permission or a team shows only in the permission API."""
    gh = FakeGitHub("public", {"alice": perm})
    p = policy()
    assert keys(p.filter([trig("1", "CONTRIBUTOR")], gh, self_login="bot")) == ["1"]
    assert keys(p.filter([trig("2", "NONE")], gh, self_login="bot")) == ["2"]
    assert gh.permission_checks == ["alice"]  # cached


def test_read_only_access_is_not_enough_on_a_public_repo():
    gh = FakeGitHub("public", {"alice": "read"})
    assert policy().filter([trig("1", "NONE")], gh, self_login="bot") == []


def test_unexpected_status_denies_and_is_retried_sooner():
    clock = Clock()
    gh = FakeGitHub("public", {"alice": "write"})
    gh.permission_status = 403
    p = policy(clock=clock)
    assert p.filter([trig("1", "NONE")], gh, self_login="bot") == []
    gh.permission_status = None
    clock.now += 61
    assert keys(p.filter([trig("2", "NONE")], gh, self_login="bot")) == ["2"]
    assert gh.permission_checks == ["alice", "alice"]


def test_permission_cache_expires():
    clock = Clock()
    gh = FakeGitHub("public")
    p = policy(clock=clock)
    p.filter([trig("1", "NONE")], gh, self_login="bot")
    clock.now += 601
    p.filter([trig("2", "NONE")], gh, self_login="bot")
    assert gh.permission_checks == ["alice", "alice"]


def test_member_minimum_needs_membership_and_write():
    gh = FakeGitHub("private", {"alice": "write", "bob": "read"})
    p = policy("MEMBER")
    # Not shown as a member: denied without asking, since membership can't be confirmed.
    assert p.filter([trig("1", "COLLABORATOR")], gh, self_login="bot") == []
    assert not gh.permission_checks
    assert keys(p.filter([trig("2", "MEMBER")], gh, self_login="bot")) == ["2"]
    assert p.filter([trig("3", "MEMBER", actor="bob")], gh, self_login="bot") == []
    assert keys(p.filter([trig("4", "OWNER", actor="carol")], gh, self_login="bot")) == ["4"]


def test_owner_minimum_admits_only_the_owner():
    gh = FakeGitHub("private", {"alice": "admin"})
    p = policy("OWNER")
    assert p.filter([trig("1", "MEMBER")], gh, self_login="bot") == []
    assert keys(p.filter([trig("2", "OWNER")], gh, self_login="bot")) == ["2"]
    assert not gh.permission_checks


def test_permission_api_failure_denies_and_is_retried_after_a_minute():
    clock = Clock()
    gh = FakeGitHub("public", {"alice": "write"})
    gh.permission_error = True
    p = policy(clock=clock)
    assert p.filter([trig("1", "NONE")], gh, self_login="bot") == []
    gh.permission_error = False
    assert p.filter([trig("2", "NONE")], gh, self_login="bot") == []  # still cached
    clock.now += 61
    assert keys(p.filter([trig("3", "NONE")], gh, self_login="bot")) == ["3"]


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
    assert gh.repo_reads == 0 and not gh.permission_checks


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
    assert not gh.permission_checks and not gh.posts
    # An association that needs no access check still counts...
    assert len(policy("CONTRIBUTOR").filter([trig("2", "CONTRIBUTOR", actor=actor, kind=kind)], gh, self_login="bot")) == 1
    # ...but write access can't be confirmed without a login.
    assert policy("CONTRIBUTOR").filter([trig("3", "MEMBER", actor=actor, kind=kind)], gh, self_login="bot") == []
    assert not gh.permission_checks


def test_advisor_daemon_checks_no_one_even_on_a_public_repo():
    from sciencehands.app.app import access_gated

    gh = FakeGitHub("public")
    polled = [trig("1", "NONE", actor="sciencehands-app[bot]"), trig("2", None, actor=None)]
    assert access_gated(lambda: polled, None, gh, self_login="advisor-human", dry_run=False)() == polled
    assert gh.repo_reads == 0 and not gh.permission_checks and not gh.posts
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
    assert "people with write access to this repository" in payload["body"]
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
