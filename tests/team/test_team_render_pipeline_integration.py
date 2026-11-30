from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

SCRIPTS = (
    Path(__file__).parents[2] / "sciencehands" / "team" / "scaffold" / "scripts"
)


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def scripts():
    return _load("sync_issue_assignments"), _load("render_team_md")


def _fake_gh(issues: list[dict], branches: list[str]):
    def gh_get(url: str, token: str):
        if "/branches" in url:
            return [{"name": b} for b in branches], None
        if "assignee=" in url:
            login = url.split("assignee=", 1)[1].split("&", 1)[0]
            return [
                i
                for i in issues
                if any(a["login"] == login for a in i.get("assignees", []))
            ], None
        return issues, None

    return gh_get


def test_roster_survives_sync_and_renders_a_populated_directory(
    scripts, monkeypatch, tmp_path
) -> None:
    """End to end: the workflow's sync step feeds the render step.

    This is the loop the bug produced: sync used to blank the AI rows, the
    directory rendered empty, and the coadvisor reopened the same roster PR.
    """
    sync, render = scripts
    people = [
        {
            "id": "ScienceHands-Coadvisor",
            "personType": "AI",
            "advisorIds": ["drwho"],
            "github_id": "",
            "plan": {"githubBranch": "", "githubIssues": ""},
        },
        {
            "id": "lit-agent",
            "personType": "AI",
            "identity_class": "literature_review",
            "advisorIds": ["ScienceHands-Coadvisor"],
            "github_id": "",
            "plan": {"githubBranch": "", "githubIssues": "#10, #11"},
        },
        {
            "id": "drwho",
            "personType": "Human",
            "advisorIds": [],
            "github_id": "drwho",
            "plan": {"githubBranch": "", "githubIssues": ""},
        },
    ]
    team_path = tmp_path / "team.json"
    team_path.write_text(json.dumps(people, indent=2) + "\n")

    issues = [
        {"number": 10, "assignees": []},
        {"number": 5, "assignees": [{"login": "drwho"}]},
    ]
    monkeypatch.setattr(sync, "TEAM_PATH", team_path)
    monkeypatch.setattr(sync, "gh_get", _fake_gh(issues, ["sciencehands/issue-10-x"]))
    monkeypatch.setenv("GITHUB_TOKEN", "t0ken")
    monkeypatch.setenv("GITHUB_REPOSITORY", "acme/widgets")

    sync.main()
    out = tmp_path / "TEAM.md"
    render.main(str(team_path), str(out), "acme/widgets")
    rendered = out.read_text()

    roster = json.loads(team_path.read_text())
    assert roster[1]["plan"]["githubIssues"] == "#10"
    assert roster[1]["plan"]["githubBranch"] == "sciencehands/issue-10-x"
    assert roster[2]["plan"]["githubIssues"] == "#5"

    assert "[#10](https://github.com/acme/widgets/issues/10)" in rendered
    assert "tree/sciencehands/issue-10-x" in rendered
    assert "[@sciencehands](https://github.com/sciencehands)" in rendered
    assert "**Direct reports:** [lit-agent](#lit-agent)" in rendered
    for generated in (team_path.read_text(), rendered):
        assert generated.endswith("\n")
        assert not generated.endswith("\n\n")
        assert all(line == line.rstrip(" \t") for line in generated.splitlines())
