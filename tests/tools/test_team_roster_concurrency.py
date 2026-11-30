from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from sciencehands.tools import team_management


def git(repo: Path, *args: str) -> str:
    location = ["--git-dir", str(repo)] if repo.name == "remote.git" else ["-C", str(repo)]
    return subprocess.run(
        ["git", *location, *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def team_repo(tmp_path, monkeypatch):
    remote = tmp_path / "remote.git"
    remote.mkdir()
    git(remote, "init", "--bare", "--initial-branch=main")
    writer = tmp_path / "writer"
    git(tmp_path, "clone", str(remote), str(writer))
    git(writer, "config", "user.name", "Test")
    git(writer, "config", "user.email", "test@example.com")
    people = [
        {"id": "coadvisor", "personType": "AI", "advisorIds": []},
        {
            "id": "worker",
            "personType": "AI",
            "advisorIds": ["coadvisor"],
            "identity_class": "literature_review",
            "plan": {"githubIssues": "#42", "githubBranch": ""},
        },
    ]
    (writer / "team.json").write_text(json.dumps(people))
    (writer / "team_plan.md").write_text("Original plan\n")
    git(writer, "add", ".")
    git(writer, "commit", "-m", "Seed team")
    git(writer, "push", "origin", "main")
    checkout = tmp_path / "coadvisor"
    git(tmp_path, "clone", str(remote), str(checkout))
    base = git(checkout, "rev-parse", "HEAD")

    monkeypatch.setattr(team_management, "load_github_token", lambda: "test-token")
    monkeypatch.setattr(team_management, "_repo_dir", lambda: checkout)
    monkeypatch.setattr(team_management, "_repo_slug", lambda _: ("o", "r"))
    run = subprocess.run
    gh_calls = []

    def fake_gh(command, **kwargs):
        if command[0] == "gh":
            gh_calls.append(command)
            output = "https://github.com/o/r/pull/1\n" if command[1:3] == ["pr", "create"] else "[]"
            return subprocess.CompletedProcess(command, 0, output, "")
        return run(command, **kwargs)

    monkeypatch.setattr(team_management.subprocess, "run", fake_gh)
    return checkout, writer, remote, people, base, gh_calls


def submit(people, base):
    return team_management.submit_team_roster_and_plan_update(
        {
            "team_json": people,
            "team_plan_md": "Updated plan\n",
            "change_summary": "Reconcile team",
            "base_commit": base,
        }
    )


@pytest.mark.parametrize("filename", ["team.json", "team_plan.md"])
def test_stale_submission_cannot_overwrite_remote_team_updates(team_repo, filename):
    checkout, writer, remote, people, base, gh_calls = team_repo
    if filename == "team.json":
        latest = json.loads((writer / filename).read_text())
        latest[1]["plan"]["githubBranch"] = "sciencehands/issue-42-analysis"
        (writer / filename).write_text(json.dumps(latest))
    else:
        (writer / filename).write_text("New remote research milestone\n")
    git(writer, "add", filename)
    git(writer, "commit", "-m", "Remote automated update")
    git(writer, "push", "origin", "main")

    result = submit(people, base)

    assert result["blocked"] is True
    assert "changed" in result["awaiting"]["error"]
    assert filename in result["awaiting"]["error"]
    assert not gh_calls
    assert git(remote, "for-each-ref", "--format=%(refname)", "refs/heads/team/") == ""
    assert git(checkout, "rev-parse", "HEAD") == base


def test_unrelated_remote_commit_does_not_block_submission(team_repo):
    checkout, writer, remote, people, base, gh_calls = team_repo
    (writer / "research.txt").write_text("Unrelated research\n")
    git(writer, "add", "research.txt")
    git(writer, "commit", "-m", "Research progress")
    git(writer, "push", "origin", "main")

    result = submit(people, base)

    assert result["success"] is True
    assert any(command[1:3] == ["pr", "create"] for command in gh_calls)
    branch = git(remote, "for-each-ref", "--format=%(refname)", "refs/heads/team/")
    assert git(remote, "show", f"{branch}:research.txt") == "Unrelated research"
    assert git(checkout, "rev-parse", "HEAD") == base


@pytest.mark.parametrize("base", [None, "", "HEAD", "--help", "f" * 40])
def test_missing_invalid_or_unknown_base_is_blocked(team_repo, base):
    checkout, writer, remote, people, original_base, gh_calls = team_repo

    result = submit(people, base)

    assert result["blocked"] is True
    assert not gh_calls
    assert git(remote, "for-each-ref", "--format=%(refname)", "refs/heads/team/") == ""


def test_fetch_failure_cannot_submit_from_stale_remote_tracking_ref(team_repo):
    checkout, writer, remote, people, base, gh_calls = team_repo
    git(checkout, "remote", "set-url", "origin", str(remote / "missing"))

    result = submit(people, base)

    assert result["blocked"] is True
    assert "fetch" in result["awaiting"]["error"].lower()
    assert not gh_calls


class LocalWorkspace:
    def execute_command(self, command):
        result = subprocess.run(
            ["sh", "-c", command], capture_output=True, text=True
        )
        return SimpleNamespace(
            exit_code=result.returncode, stdout=result.stdout, stderr=result.stderr
        )


def refresh(checkout):
    from sciencehands.app.base_runner import _refresh_coadvisor_heartbeat

    return _refresh_coadvisor_heartbeat(LocalWorkspace(), str(checkout))


def test_heartbeat_refresh_preserves_discovered_branch_and_allows_update(team_repo):
    checkout, writer, remote, people, base, gh_calls = team_repo
    latest = json.loads((writer / "team.json").read_text())
    latest[1]["plan"]["githubBranch"] = "sciencehands/issue-42-analysis"
    (writer / "team.json").write_text(json.dumps(latest))
    git(writer, "add", "team.json")
    git(writer, "commit", "-m", "Discover remote branch")
    git(writer, "push", "origin", "main")

    message = refresh(checkout)

    assert "FAILED" not in message
    refreshed_base = git(checkout, "rev-parse", "HEAD")
    assert refreshed_base == git(writer, "rev-parse", "HEAD")
    assert refreshed_base in message
    reread = json.loads((checkout / "team.json").read_text())
    assert reread == latest
    result = submit(reread, refreshed_base)
    assert result["success"] is True
    branch = git(remote, "for-each-ref", "--format=%(refname)", "refs/heads/team/")
    assert json.loads(git(remote, "show", f"{branch}:team.json")) == latest


def test_remote_update_after_heartbeat_refresh_is_blocked(team_repo):
    checkout, writer, remote, people, base, gh_calls = team_repo
    assert "FAILED" not in refresh(checkout)
    base = git(checkout, "rev-parse", "HEAD")
    (writer / "team_plan.md").write_text("Concurrent remote plan update\n")
    git(writer, "add", "team_plan.md")
    git(writer, "commit", "-m", "Concurrent update")
    git(writer, "push", "origin", "main")

    result = submit(people, base)

    assert result["blocked"] is True
    assert "team_plan.md" in result["awaiting"]["error"]
    assert not gh_calls


@pytest.mark.parametrize(
    "state", ["dirty", "staged", "untracked", "other-branch", "ahead", "diverged", "fetch-fails"]
)
def test_heartbeat_refresh_failure_preserves_local_work(team_repo, state):
    checkout, writer, remote, people, base, gh_calls = team_repo
    if state in ("dirty", "staged"):
        (checkout / "team_plan.md").write_text("Uncommitted local plan\n")
        if state == "staged":
            git(checkout, "add", "team_plan.md")
    elif state == "untracked":
        (checkout / "notes.txt").write_text("Uncommitted research\n")
    elif state == "other-branch":
        git(checkout, "switch", "-c", "local-work")
    elif state in ("ahead", "diverged"):
        (checkout / "team_plan.md").write_text("Committed local plan\n")
        git(checkout, "add", "team_plan.md")
        git(
            checkout, "-c", "user.name=Test", "-c", "user.email=test@example.com",
            "commit", "-m", "Local plan",
        )
        if state == "diverged":
            (writer / "team_plan.md").write_text("Different remote plan\n")
            git(writer, "add", "team_plan.md")
            git(writer, "commit", "-m", "Remote plan")
            git(writer, "push", "origin", "main")
    else:
        git(checkout, "remote", "set-url", "origin", str(remote / "missing"))
    head = git(checkout, "rev-parse", "HEAD")
    status = git(checkout, "status", "--porcelain")
    plan = (checkout / "team_plan.md").read_text()
    branch = git(checkout, "symbolic-ref", "--short", "HEAD")

    message = refresh(checkout)

    assert "FAILED" in message
    assert "Do not submit" in message
    assert git(checkout, "rev-parse", "HEAD") == head
    assert git(checkout, "status", "--porcelain") == status
    assert git(checkout, "symbolic-ref", "--short", "HEAD") == branch
    assert (checkout / "team_plan.md").read_text() == plan
    if state == "untracked":
        assert (checkout / "notes.txt").read_text() == "Uncommitted research\n"


def test_mcp_submission_forwards_required_base_commit(monkeypatch):
    from thes_mcp.coadvisor import delegation_mcp_server as server

    calls = []

    async def call(name, **kwargs):
        calls.append((name, kwargs))
        return {"success": True}

    monkeypatch.setattr(server, "call", call)
    base = "a" * 40
    result = asyncio.run(
        server.submit_team_roster_and_plan_update("[]", "Plan", "Summary", base)
    )

    assert result == {"success": True}
    assert calls == [
        (
            "submit_team_roster_and_plan_update",
            {
                "team_json": "[]",
                "team_plan_md": "Plan",
                "change_summary": "Summary",
                "base_commit": base,
            },
        )
    ]
