from __future__ import annotations

import base64
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from requests.exceptions import Timeout

from sciencehands.app import base_runner
from sciencehands.app.base_runner import (
    _load_team_trigger_prompt,
    build_GitHub_IssuePR_message,
    build_GitHub_trigger_prompt,
)
from sciencehands.app.data_models import Trigger
from sciencehands.app.role_config import load_role_config
from sciencehands.team.scaffold.scripts.gen_team_json import build_roster


@pytest.fixture
def team_contents():
    data_dir = Path(__file__).resolve().parents[1] / "data" / "team_bootstrap"
    return {
        filename: (data_dir / filename).read_text(encoding="utf-8")
        for filename in ("team_plan.md", "team.json")
    }


@pytest.fixture
def github_team_contents(monkeypatch, team_contents):
    def get_contents(path, token):
        assert path.startswith("/repos/o/r/contents/")
        assert token == "token"
        text = team_contents[path.rsplit("/", 1)[-1]]
        return {
            "encoding": "base64",
            "content": base64.b64encode(text.encode()).decode(),
        }

    lookup = Mock(side_effect=get_contents)
    monkeypatch.setattr(base_runner, "gh_get", lookup)
    return lookup


def test_team_fixture_matches_fresh_scaffold(team_contents):
    assert team_contents["team_plan.md"] == ""
    assert json.loads(team_contents["team.json"]) == build_roster(["alice"])


@pytest.mark.parametrize("humans", [[], ["alice"], ["alice", "bob"]])
def test_team_plan_is_not_populated_for_fresh_scaffold(
    team_contents, github_team_contents, humans
):
    if humans != ["alice"]:
        team_contents["team.json"] = json.dumps(build_roster(humans))

    assert not base_runner._team_plan_is_populated("o", "r", "token")
    assert github_team_contents.call_count == 2


@pytest.mark.parametrize("change", ["plan", "member", "assignment", "metadata"])
def test_team_plan_is_populated_when_either_file_changes(
    team_contents, github_team_contents, change
):
    roster = json.loads(team_contents["team.json"])
    if change == "plan":
        team_contents["team_plan.md"] = "# Research plan\nInvestigate the dataset."
    elif change == "member":
        roster.append({"id": "LiteratureAgent", "personType": "AI"})
    elif change == "assignment":
        roster[0]["plan"]["githubIssues"] = "#12"
    else:
        roster[1]["metadata"]["consultOn"] = "Data analysis"
    team_contents["team.json"] = json.dumps(roster)

    assert base_runner._team_plan_is_populated("o", "r", "token")


@pytest.mark.parametrize("roster", ["[]", "{}", "null", "not JSON", "[null]"])
def test_team_plan_is_populated_for_non_seed_roster(
    team_contents, github_team_contents, roster
):
    team_contents["team.json"] = roster

    assert base_runner._team_plan_is_populated("o", "r", "token")


@pytest.mark.parametrize("error", [
    RuntimeError("GitHub GET failed: 404"),
    RuntimeError("GitHub GET failed: 403"),
    Timeout("GitHub request timed out"),
])
def test_team_plan_lookup_failure_suppresses_bootstrap(github_team_contents, error):
    github_team_contents.side_effect = error

    assert base_runner._team_plan_is_populated("o", "r", "token")


@pytest.mark.parametrize("response", [
    {"encoding": "base64", "content": "%%%"},
    {"encoding": "none", "content": ""},
    {},
])
def test_malformed_github_contents_suppress_bootstrap(github_team_contents, response):
    github_team_contents.side_effect = None
    github_team_contents.return_value = response

    assert base_runner._team_plan_is_populated("o", "r", "token")


@pytest.mark.parametrize("plan,expected", [("", True), ("Research plan", False)])
def test_bootstrap_gate_integrates_scaffold_lookup(
    team_contents, github_team_contents, plan, expected
):
    team_contents["team_plan.md"] = plan

    assert base_runner._should_bootstrap_team(
        {"autonomous_mode": True}, _trigger("discussion_comment"),
        "coadvisor", "o", "r", "token",
    ) is expected


@pytest.mark.parametrize("config,kind,role", [
    ({}, "discussion_comment", "coadvisor"),
    ({"autonomous_mode": True}, "issue_comment", "coadvisor"),
    ({"autonomous_mode": True}, "discussion_comment", "cosolver"),
])
def test_bootstrap_gate_rejects_other_triggers(github_team_contents, config, kind, role):
    assert not base_runner._should_bootstrap_team(
        config, _trigger(kind), role, "o", "r", "token",
    )
    github_team_contents.assert_not_called()


def _trigger(kind: str, *, body: str | None = "Body", discussion_id: str | None = None):
    return Trigger(
        kind=kind,
        url="https://github.com/o/r/issues/1",
        title="Issue #1",
        body=body,
        actor="alice",
        key="k1",
        repo="o/r",
        number=1,
        discussion_comment_id=discussion_id,
    )


def test_team_trigger_prompt_template_is_configurable(tmp_path):
    prompt_dir = tmp_path / "agents" / "prompts" / "coadvisor"
    prompt_dir.mkdir(parents=True)
    (prompt_dir / "team_trigger.aa.txt").write_text("default prompt")
    (prompt_dir / "custom.txt").write_text("custom prompt")

    assert _load_team_trigger_prompt({}, package_root=tmp_path) == "default prompt"
    assert (
        _load_team_trigger_prompt(
            {"team_trigger_template": "custom.txt"}, package_root=tmp_path
        )
        == "custom prompt"
    )


def test_team_trigger_prompt_template_rejects_paths_outside_prompt_dir(tmp_path):
    with pytest.raises(ValueError, match="team_trigger_template"):
        _load_team_trigger_prompt(
            {"team_trigger_template": "../outside.txt"}, package_root=tmp_path
        )


def test_default_coadvisor_config_selects_packaged_team_trigger_prompt():
    agent_config, _ = load_role_config("coadvisor", "default.yaml")

    assert agent_config["team_trigger_template"] == "team_trigger.aa.txt"
    assert _load_team_trigger_prompt(agent_config).startswith("## 1.")


def test_build_github_trigger_prompt_issue_contains_required_sections():
    text = build_GitHub_trigger_prompt(
        _trigger("issue_created"),
        "Thread context here",
        repo_instructions="repo rules",
        agents_md="agent rules",
    )
    assert "## Current Trigger" in text
    assert "Kind: issue_created" in text
    assert "Issue: #1" in text
    assert "## Issue Thread Context" in text
    assert "repo rules" in text
    assert "agent rules" in text


def test_build_github_trigger_prompt_pr_contains_required_sections():
    text = build_GitHub_trigger_prompt(_trigger("pr_created"), "PR thread")
    assert "Kind: pr_created" in text
    assert "## Issue Thread Context" in text
    assert "PR thread" in text


def test_build_github_trigger_prompt_discussion_contains_reply_context():
    text = build_GitHub_trigger_prompt(
        _trigger("discussion_comment", discussion_id="DC_1"),
        "",
    )
    assert "## Discussion Comment" in text
    assert "reply_to_comment_id=DC_1" in text
    assert "Discussion comment node id: DC_1" in text


def test_build_github_issuepr_message_omits_optional_sections_when_empty():
    trig = _trigger("issue_comment", body=None)
    text = build_GitHub_IssuePR_message(trig, "", is_main_role=False)
    assert "Thread context:" not in text
    assert "Message:" not in text
    assert "Post the final response" not in text


@pytest.mark.parametrize("kind", ["cosolver_task", "swe_agent_task"])
@pytest.mark.parametrize("thread", ["", "State: open\n(no body)", "Issue thread ctx"])
def test_build_github_trigger_prompt_delegated_task_includes_task_instructions(kind, thread):
    trig = Trigger(
        kind=kind,
        url="https://github.com/o/r/issues/7",
        title="Task #7",
        body="Run the full analysis pipeline on dataset v2.",
        actor="coadvisor",
        key="k_cs",
        repo="o/r",
        number=7,
    )
    text = build_GitHub_trigger_prompt(trig, thread)
    assert "## Your task" in text
    assert text.count(trig.body) == 1
    if thread:
        assert thread in text


    trig = _trigger("issue_comment", body="hello")
    text = build_GitHub_IssuePR_message(trig, "ctx", is_main_role=True)
    assert "Message:\nhello" in text
    assert "Thread context:\nctx" in text
    assert "Post the final response" in text
