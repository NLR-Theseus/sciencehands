from __future__ import annotations

import importlib.util
from pathlib import Path

import sciencehands.tools.team_management as team_management


def _load_team_seed():
    path = (
        Path(__file__).parents[2]
        / "sciencehands"
        / "team"
        / "scaffold"
        / "scripts"
        / "gen_team_json.py"
    )
    spec = importlib.util.spec_from_file_location("gen_team_json", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_seeded_recruited_ai_reports_to_coadvisor_and_human() -> None:
    seed = _load_team_seed()
    roster = seed.build_roster(["human-pi"])
    coadvisor = roster[0]

    recruited = {
        "id": "literature-agent",
        "personType": "AI",
        "advisorIds": [coadvisor["id"], "human-pi"],
        "identity_class": "literature_review",
    }

    assert coadvisor["advisorIds"] == ["human-pi"]
    assert team_management._validate_team(roster + [recruited]) == []


def test_legacy_single_advisor_roster_remains_valid() -> None:
    roster = [
        {"id": "coadvisor", "personType": "AI", "advisorId": ""},
        {
            "id": "worker",
            "personType": "AI",
            "advisorId": "coadvisor",
            "identity_class": "literature_review",
        },
    ]

    assert team_management._validate_team(roster) == []


def test_recruited_ai_must_include_coadvisor() -> None:
    roster = [
        {"id": "coadvisor", "personType": "AI", "advisorIds": []},
        {"id": "human-pi", "personType": "Human", "advisorIds": []},
        {
            "id": "worker",
            "personType": "AI",
            "advisorIds": ["human-pi"],
            "identity_class": "literature_review",
        },
    ]

    errors = team_management._validate_team(roster)

    assert any("must include the Co-Advisor" in error for error in errors)


def test_ai_identity_without_identity_class_is_not_mistaken_for_a_coadvisor() -> None:
    """Such a row passed validation advisor-less, so it charted with no edges."""
    roster = [
        {"id": "coadvisor", "personType": "AI", "advisorIds": []},
        {"id": "human-pi", "personType": "Human", "advisorIds": []},
        {"id": "worker", "personType": "AI", "advisorIds": []},
    ]

    errors = team_management._validate_team(roster)

    assert any("exactly one Co-Advisor" in error for error in errors)


def test_single_coadvisor_roster_has_no_coadvisor_count_error() -> None:
    roster = [
        {"id": "coadvisor", "personType": "AI", "advisorIds": []},
        {"id": "human-pi", "personType": "Human", "advisorIds": []},
        {
            "id": "worker",
            "personType": "AI",
            "advisorIds": ["coadvisor"],
            "identity_class": "literature_review",
        },
    ]

    assert team_management._validate_team(roster) == []

import pytest


@pytest.mark.parametrize(
    "host, expected",
    [
        ("github.com", "https://api.github.com"),
        ("https://github.com/", "https://api.github.com"),
        ("github.nlr.gov", "https://github.nlr.gov/api/v3"),
        ("https://GitHub.NLR.gov/", "https://github.nlr.gov/api/v3"),
        ("acme.ghe.com", "https://api.acme.ghe.com"),
        ("api.acme.ghe.com", "https://api.acme.ghe.com"),
    ],
)
def test_contributor_api_base_accepts_the_host_spellings_settings_do(monkeypatch, host, expected):
    """A URL-form setting once produced https://https://github.com//api/v3."""
    for name in ("GITHUB_API_URL", "GITHUB_API_BASE", "GH_HOST"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SCIENCEHANDS_GITHUB_HOST", host)
    assert _load_team_seed()._api_base() == expected
