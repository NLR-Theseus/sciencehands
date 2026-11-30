from pathlib import Path

import pytest


ROOT = Path(__file__).parents[2]

ADVISOR_PROMPT_DIR = (
    ROOT / "sciencehands" / "agents" / "prompts" / "simulated_research_advisor"
)
ADVISOR_PROMPTS = (
    "auto_approve.aa.j2",
    "auto_approve_with_persona.aa.j2",
    "pr_review_with_persona.aa.j2",
)


@pytest.mark.parametrize("filename", ADVISOR_PROMPTS)
def test_mergeability_is_checked_before_any_merge(filename: str) -> None:
    """Alex must not announce a merge it then discovers it cannot perform."""
    prompt = (ADVISOR_PROMPT_DIR / filename).read_text()

    assert "CONFLICTING" in prompt
    assert "UNKNOWN" in prompt, "an unresolved mergeable state must not read as mergeable"
    assert prompt.index("--json mergeable") < prompt.index("gh pr merge")


@pytest.mark.parametrize("filename", ADVISOR_PROMPTS)
def test_advisor_may_stay_silent(filename: str) -> None:
    """Not every comment is addressed to Alex; silence has to be an allowed turn."""
    prompt = (ADVISOR_PROMPT_DIR / filename).read_text()

    assert "take NO action" in prompt
    assert "post_issue_PR_comment" in prompt


def test_pr_review_honors_task_completion_contracts() -> None:
    prompt = (ADVISOR_PROMPT_DIR / "pr_review_with_persona.aa.j2").read_text()

    assert "task contract" in prompt
    assert "completion markers" in prompt
    assert "result artifacts" in prompt
    assert "@sciencehands" in prompt
