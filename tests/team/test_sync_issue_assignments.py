from __future__ import annotations

import importlib.util
import json
import urllib.parse
from pathlib import Path

import pytest


def _load_sync():
    path = (
        Path(__file__).parents[2]
        / "sciencehands"
        / "team"
        / "scaffold"
        / "scripts"
        / "sync_issue_assignments.py"
    )
    spec = importlib.util.spec_from_file_location("sync_issue_assignments", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeGitHub:
    """Serves the three endpoints the sync script uses, from in-memory fixtures."""

    def __init__(self, issues: list[dict], branches: list[str]) -> None:
        self.issues = issues
        self.branches = branches
        self.calls: list[str] = []

    def __call__(self, url: str, token: str):
        self.calls.append(url)
        parsed = urllib.parse.urlparse(url)
        params = urllib.parse.parse_qs(parsed.query)
        if parsed.path.endswith("/branches"):
            return [{"name": b} for b in self.branches], None
        if parsed.path.endswith("/issues"):
            assignee = params.get("assignee", [None])[0]
            items = [i for i in self.issues if i.get("state") == "open"]
            if assignee:
                items = [
                    i
                    for i in items
                    if any(a["login"] == assignee for a in i.get("assignees", []))
                ]
            return items, None
        raise AssertionError(f"unexpected URL: {url}")


def _issue(number: int, state: str = "open", assignees: list[str] | None = None) -> dict:
    item = {
        "number": number,
        "state": state,
        "assignees": [{"login": a} for a in (assignees or [])],
    }
    return item


def _run(sync, monkeypatch, tmp_path: Path, people: list[dict], fake: FakeGitHub):
    team_path = tmp_path / "team.json"
    team_path.write_text(json.dumps(people, indent=2) + "\n")
    monkeypatch.setattr(sync, "TEAM_PATH", team_path)
    monkeypatch.setattr(sync, "gh_get", fake)
    monkeypatch.setenv("GITHUB_TOKEN", "t0ken")
    monkeypatch.setenv("GITHUB_REPOSITORY", "acme/widgets")
    sync.main()
    return json.loads(team_path.read_text())


def _member(pid: str, person_type: str, github_id: str = "", **plan) -> dict:
    return {
        "id": pid,
        "personType": person_type,
        "advisorIds": [],
        "github_id": github_id,
        "plan": {
            "githubBranch": plan.get("branch", ""),
            "githubIssues": plan.get("issues", ""),
        },
    }


@pytest.fixture()
def sync():
    return _load_sync()


def test_handle_less_ai_row_keeps_its_open_issues(sync, monkeypatch, tmp_path) -> None:
    """The regression: an AI Identity has no handle, so assignees must not clear it."""
    people = [_member("lit-agent", "AI", issues="#10, #12")]
    fake = FakeGitHub([_issue(10), _issue(12)], branches=[])

    result = _run(sync, monkeypatch, tmp_path, people, fake)

    assert result[0]["plan"]["githubIssues"] == "#10, #12"


def test_closed_issue_ref_is_pruned_from_handle_less_row(
    sync, monkeypatch, tmp_path
) -> None:
    people = [_member("lit-agent", "AI", issues="#10, #12")]
    fake = FakeGitHub([_issue(10), _issue(12, state="closed")], branches=[])

    result = _run(sync, monkeypatch, tmp_path, people, fake)

    assert result[0]["plan"]["githubIssues"] == "#10"


def test_issue_missing_entirely_is_pruned(sync, monkeypatch, tmp_path) -> None:
    """A deleted/transferred issue never appears in the open list; drop the ref."""
    people = [_member("lit-agent", "AI", issues="#10, #999")]
    fake = FakeGitHub([_issue(10)], branches=[])

    result = _run(sync, monkeypatch, tmp_path, people, fake)

    assert result[0]["plan"]["githubIssues"] == "#10"


def test_human_row_is_rewritten_from_assignees(sync, monkeypatch, tmp_path) -> None:
    people = [_member("dr-who", "Human", github_id="drwho", issues="#1")]
    fake = FakeGitHub(
        [_issue(4, assignees=["drwho"]), _issue(2, assignees=["drwho"])], branches=[]
    )

    result = _run(sync, monkeypatch, tmp_path, people, fake)

    assert result[0]["plan"]["githubIssues"] == "#2, #4"


def test_pull_requests_are_excluded_from_assignee_results(
    sync, monkeypatch, tmp_path
) -> None:
    people = [_member("dr-who", "Human", github_id="drwho")]
    pr = _issue(7, assignees=["drwho"])
    pr["pull_request"] = {"url": "https://example.invalid/pulls/7"}
    fake = FakeGitHub([_issue(3, assignees=["drwho"]), pr], branches=[])

    result = _run(sync, monkeypatch, tmp_path, people, fake)

    assert result[0]["plan"]["githubIssues"] == "#3"


def test_branch_is_derived_from_live_issue_scoped_ref(
    sync, monkeypatch, tmp_path
) -> None:
    people = [_member("lit-agent", "AI", issues="#7")]
    fake = FakeGitHub(
        [_issue(7)],
        branches=["main", "sciencehands/issue-7-numeric-tokenizers", "other/thing"],
    )

    result = _run(sync, monkeypatch, tmp_path, people, fake)

    assert result[0]["plan"]["githubBranch"] == "sciencehands/issue-7-numeric-tokenizers"


def test_branches_for_multiple_issues_are_joined(sync, monkeypatch, tmp_path) -> None:
    people = [_member("lit-agent", "AI", issues="#7, #9")]
    fake = FakeGitHub(
        [_issue(7), _issue(9)],
        branches=["sciencehands/issue-9-b", "sciencehands/issue-7-a"],
    )

    result = _run(sync, monkeypatch, tmp_path, people, fake)

    assert (
        result[0]["plan"]["githubBranch"]
        == "sciencehands/issue-7-a, sciencehands/issue-9-b"
    )


def test_existing_branch_survives_when_no_ref_matches(
    sync, monkeypatch, tmp_path
) -> None:
    """Never blank a coadvisor-written branch just because the ref isn't found."""
    people = [_member("lit-agent", "AI", issues="#7", branch="hand/written-branch")]
    fake = FakeGitHub([_issue(7)], branches=["main"])

    result = _run(sync, monkeypatch, tmp_path, people, fake)

    assert result[0]["plan"]["githubBranch"] == "hand/written-branch"


def test_row_with_no_issues_keeps_empty_branch(sync, monkeypatch, tmp_path) -> None:
    people = [_member("lit-agent", "AI")]
    fake = FakeGitHub([_issue(7)], branches=["sciencehands/issue-7-a"])

    result = _run(sync, monkeypatch, tmp_path, people, fake)

    assert result[0]["plan"]["githubBranch"] == ""
    assert result[0]["plan"]["githubIssues"] == ""


def test_second_run_is_a_no_op(sync, monkeypatch, tmp_path, capsys) -> None:
    """Idempotence is what stops the reconciliation PR / merge loop."""
    people = [
        _member("lit-agent", "AI", issues="#7, #8"),
        _member("dr-who", "Human", github_id="drwho"),
    ]
    branches = ["sciencehands/issue-7-a"]
    issues = [_issue(7), _issue(8, state="closed"), _issue(3, assignees=["drwho"])]

    team_path = tmp_path / "team.json"
    team_path.write_text(json.dumps(people, indent=2) + "\n")
    monkeypatch.setattr(sync, "TEAM_PATH", team_path)
    monkeypatch.setattr(sync, "gh_get", FakeGitHub(issues, branches))
    monkeypatch.setenv("GITHUB_TOKEN", "t0ken")
    monkeypatch.setenv("GITHUB_REPOSITORY", "acme/widgets")

    sync.main()
    after_first = team_path.read_text()

    monkeypatch.setattr(sync, "gh_get", FakeGitHub(issues, branches))
    sync.main()

    assert team_path.read_text() == after_first
    assert "already reflects current assignments" in capsys.readouterr().out


def test_missing_plan_key_is_tolerated(sync, monkeypatch, tmp_path) -> None:
    people = [{"id": "lit-agent", "personType": "AI", "github_id": ""}]
    fake = FakeGitHub([_issue(7)], branches=[])

    result = _run(sync, monkeypatch, tmp_path, people, fake)

    assert result[0].get("plan", {}).get("githubIssues", "") == ""


def test_malformed_issue_ref_is_dropped(sync, monkeypatch, tmp_path) -> None:
    people = [_member("lit-agent", "AI", issues="see #10 and the notes")]
    fake = FakeGitHub([_issue(10)], branches=[])

    result = _run(sync, monkeypatch, tmp_path, people, fake)

    assert result[0]["plan"]["githubIssues"] == "#10"
