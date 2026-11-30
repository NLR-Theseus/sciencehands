#!/usr/bin/env python3
"""Unit tests for the team-render ruleset-bypass automation.

Usage:
    python tests/test_team_protection.py
"""

from __future__ import annotations

import pytest

from sciencehands.app import team_protection as tp

APP_ID = 4089411


class FakeResp:
    def __init__(self, status_code, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self):
        return self._payload


class FakeRequests:
    """Stand-in for the `requests` module."""

    def __init__(self, rulesets, put_status=200):
        self.rulesets = rulesets
        self.put_status = put_status
        self.puts = []

    def get(self, url, headers=None, timeout=None):
        if url.endswith("/rulesets"):
            return FakeResp(200, [{"id": rid} for rid in self.rulesets])
        rid = int(url.rsplit("/", 1)[1])
        return FakeResp(200, self.rulesets[rid])

    def put(self, url, headers=None, json=None, timeout=None):
        rid = int(url.rsplit("/", 1)[1])
        self.puts.append((rid, json))
        return FakeResp(self.put_status, {}, text="err")


def _ruleset(rid, *, bypass=None, source_type="Repository", requires_pr=True):
    return {
        "id": rid,
        "name": f"ruleset-{rid}",
        "target": "branch",
        "enforcement": "active",
        "source_type": source_type,
        "conditions": {},
        "rules": [{"type": "pull_request"}] if requires_pr else [{"type": "deletion"}],
        "bypass_actors": bypass or [],
    }


@pytest.fixture
def run():
    def _run(rulesets, *, put_status=200):
        fake = FakeRequests({r["id"]: r for r in rulesets}, put_status=put_status)
        logs: list[str] = []
        orig = tp.requests
        tp.requests = fake
        try:
            result = tp.ensure_team_render_bypass("o/r", "tok", APP_ID, log=logs.append)
        finally:
            tp.requests = orig
        return result, fake, "\n".join(logs)

    return _run


def test_adds_when_missing(run):
    result, fake, _ = run([_ruleset(1, bypass=[])])
    assert result is True
    assert len(fake.puts) == 1
    actors = fake.puts[0][1]["bypass_actors"]
    assert any(
        a["actor_type"] == "Integration" and a["actor_id"] == APP_ID for a in actors
    )


def test_idempotent_noop(run):
    existing = [{"actor_type": "Integration", "actor_id": APP_ID, "bypass_mode": "always"}]
    result, fake, logs = run([_ruleset(1, bypass=existing)])
    assert result is True
    assert len(fake.puts) == 0
    assert "already on all" in logs


def test_org_ruleset_skipped(run):
    result, fake, logs = run([_ruleset(1, bypass=[], source_type="Organization")])
    assert len(fake.puts) == 0
    assert result is False
    assert "org-level" in logs and "organization ruleset settings" in logs


def test_404_non_admin_message(run):
    result, _, logs = run([_ruleset(1, bypass=[])], put_status=404)
    assert result is False
    assert "not a repo admin" in logs
    assert "SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN" in logs


def test_no_pr_ruleset(run):
    result, fake, _ = run([_ruleset(1, requires_pr=False)])
    assert result is True
    assert len(fake.puts) == 0


def test_hidden_bypass_list_is_left_alone(run):
    # A non-admin token gets the ruleset without bypass_actors. That means "can't
    # see", not "empty": writing would 403 and could not keep the existing actors.
    hidden = _ruleset(1)
    del hidden["bypass_actors"]
    result, fake, logs = run([hidden])
    assert fake.puts == []
    assert result is False
    assert "cannot see the bypass list" in logs
    assert "gh api repos/o/r/rulesets/1 --jq .bypass_actors" in logs
    assert "SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN" not in logs


def main() -> int:
    return pytest.main([__file__, "-v"])


if __name__ == "__main__":
    raise SystemExit(main())
