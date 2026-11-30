from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest


def _load_render():
    path = (
        Path(__file__).parents[2]
        / "sciencehands"
        / "team"
        / "scaffold"
        / "scripts"
        / "render_team_md.py"
    )
    spec = importlib.util.spec_from_file_location("render_team_md", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def render():
    return _load_render()


def _write(tmp_path: Path, people: list[dict]) -> Path:
    infile = tmp_path / "team.json"
    infile.write_text(json.dumps(people) + "\n")
    return infile


def _render(render_mod, tmp_path: Path, people: list[dict], slug="acme/widgets") -> str:
    outfile = tmp_path / "TEAM.md"
    render_mod.main(str(_write(tmp_path, people)), str(outfile), slug)
    return outfile.read_text()


def _coadvisor(**over) -> dict:
    row = {
        "id": "ScienceHands-Coadvisor",
        "personType": "AI",
        "advisorIds": ["dr-who"],
        "github_id": "",
        "plan": {"githubBranch": "", "githubIssues": ""},
    }
    row.update(over)
    return row


def _identity(pid="lit-agent", **over) -> dict:
    row = {
        "id": pid,
        "personType": "AI",
        "identity_class": "literature_review",
        "advisorIds": ["ScienceHands-Coadvisor"],
        "github_id": "",
        "plan": {"githubBranch": "", "githubIssues": ""},
    }
    row.update(over)
    return row


def _human(**over) -> dict:
    row = {
        "id": "dr-who",
        "personType": "Human",
        "advisorIds": [],
        "github_id": "drwho",
        "plan": {"githubBranch": "", "githubIssues": ""},
    }
    row.update(over)
    return row


def test_ai_rows_show_the_shared_sciencehands_handle(render, tmp_path) -> None:
    out = _render(render, tmp_path, [_coadvisor(), _identity(), _human()])

    assert out.count("[@sciencehands](https://github.com/sciencehands)") == 4
    assert "[@drwho](https://github.com/drwho)" in out


@pytest.mark.parametrize("people", [
    [],
    [_identity()],
    [_identity(metadata={"reputation": {"merged_prs": "", "first_seen": " \t"}})],
])
def test_generated_markdown_has_clean_whitespace(render, tmp_path, people) -> None:
    out = _render(render, tmp_path, people)
    assert out.endswith("\n")
    assert not out.endswith("\n\n")
    assert all(line == line.rstrip(" \t") for line in out.splitlines())
    assert _render(render, tmp_path, people) == out


def test_human_without_handle_still_renders_em_dash(render, tmp_path) -> None:
    out = _render(render, tmp_path, [_human(github_id="")])

    assert "@sciencehands" not in out
    assert "| — |" in out


def test_ai_id_links_to_its_card_not_the_shared_profile(render, tmp_path) -> None:
    out = _render(render, tmp_path, [_coadvisor(), _identity()])

    assert "[lit-agent](#lit-agent)" in out
    assert "[lit-agent](https://github.com/sciencehands)" not in out


def test_issue_and_branch_cells_are_linked(render, tmp_path) -> None:
    identity = _identity(
        plan={"githubBranch": "sciencehands/issue-10-x", "githubIssues": "#10, #12"}
    )
    out = _render(render, tmp_path, [_coadvisor(), identity])

    assert "[#10](https://github.com/acme/widgets/issues/10)" in out
    assert "[#12](https://github.com/acme/widgets/issues/12)" in out
    assert (
        "[`sciencehands/issue-10-x`]"
        "(https://github.com/acme/widgets/tree/sciencehands/issue-10-x)" in out
    )


def test_comma_joined_branches_are_linked_individually(render, tmp_path) -> None:
    identity = _identity(
        plan={
            "githubBranch": "sciencehands/issue-7-a, sciencehands/issue-9-b",
            "githubIssues": "#7, #9",
        }
    )
    out = _render(render, tmp_path, [_coadvisor(), identity])

    assert "tree/sciencehands/issue-7-a" in out
    assert "tree/sciencehands/issue-9-b" in out
    assert "tree/sciencehands/issue-7-a, sciencehands/issue-9-b" not in out


def test_coadvisor_lists_its_identities_as_direct_reports(render, tmp_path) -> None:
    out = _render(
        render, tmp_path, [_coadvisor(), _identity(), _identity("data-agent"), _human()]
    )
    card = out.split("### ScienceHands-Coadvisor", 1)[1]

    assert "**Direct reports:** [lit-agent](#lit-agent), [data-agent](#data-agent)" in card


def test_legacy_singular_advisor_id_still_produces_direct_reports(
    render, tmp_path
) -> None:
    people = [
        {"id": "coadvisor", "personType": "AI", "advisorId": ""},
        {
            "id": "worker",
            "personType": "AI",
            "identity_class": "literature_review",
            "advisorId": "coadvisor",
        },
    ]
    out = _render(render, tmp_path, people)
    card = out.split("### coadvisor", 1)[1]

    assert "**Direct reports:** [worker](#worker)" in card


def test_member_with_no_reports_renders_em_dash(render, tmp_path) -> None:
    out = _render(render, tmp_path, [_coadvisor(), _identity()])
    card = out.split("### lit-agent", 1)[1]

    assert "**Direct reports:** —" in card


@pytest.mark.parametrize(
    "env, expected",
    [
        ({}, "https://github.com"),
        ({"SCIENCEHANDS_GITHUB_HOST": "github.nlr.gov"}, "https://github.nlr.gov"),
        ({"GH_HOST": "https://GitHub.NLR.gov/"}, "https://github.nlr.gov"),
        ({"SCIENCEHANDS_GITHUB_HOST": "api.acme.ghe.com"}, "https://acme.ghe.com"),
        # Inside Actions the runner's own server URL wins.
        ({"GITHUB_SERVER_URL": "https://ghes.example/", "GH_HOST": "github.nlr.gov"},
         "https://ghes.example"),
    ],
)
def test_links_follow_the_configured_host_outside_actions(monkeypatch, env, expected):
    """install.sh pre-renders TEAM.md outside Actions, where only the host setting is set."""
    for name in ("GITHUB_SERVER_URL", "SCIENCEHANDS_GITHUB_HOST", "GH_HOST"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert _load_render().SERVER_URL == expected
