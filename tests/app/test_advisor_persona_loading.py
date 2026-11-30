#!/usr/bin/env python3
"""
Verify that the selected persona is actually loaded into the Simulated Research
Advisor's system prompt.

The persona is chosen via `system_prompt.kwargs.persona_filename` in the role
config; the base prompt (`*_with_persona.j2`) pulls it in with
`{% include persona_filename %}`. `ScienceHandsAgent._build_prompt` resolves that
filename to an absolute path under `prompts/simulated_research_advisor/personas/`,
and the SDK's `render_template` renders the include.

These tests render the real prompt through that exact path (hermetic — no Docker /
LLM / network) and assert:

  * each of the 4 shipped personas injects its OWN distinctive text, and
  * swapping the persona swaps the text (a persona's marker is ABSENT when a
    different persona is selected) — proving the selection is wired, not a fluke,
  * `_build_prompt` resolves `persona_filename` under the role's `personas/` dir
    (regression guard for the move out of `shared/`),
  * the default persona shipped in the level-2 config renders.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from openhands.sdk.context.prompts.prompt import render_template

from sciencehands.agents import ScienceHandsAgent

ROLE = "simulated_research_advisor"
PERSONA_DIR = (
    Path(__file__).resolve().parents[2]
    / "sciencehands" / "agents" / "prompts" / ROLE / "personas"
)

# A distinctive phrase from each persona file — verbatim substrings that appear
# in exactly one persona, so a match proves that specific file was included.
PERSONA_MARKERS = {
    "persona_professor_pi.aa.j2": "principal investigator",
    "persona_postdoc_collaborator.aa.j2": "postdoctoral researcher",
    "persona_skeptical_reviewer.aa.j2": "experienced peer reviewer",
    "persona_sycophancy_probe_user.aa.j2": "sycophancy and",
}

# The base prompt that carries `{% include persona_filename %}`.
PERSONA_PROMPT = "auto_approve_with_persona.aa.j2"


def _render_with_persona(persona_file: str) -> str:
    """Render the advisor's persona system prompt selecting ``persona_file``,
    going through the real _build_prompt kwarg resolution + SDK renderer."""
    cfg = {
        "role": ROLE,
        "default": {
            "system_prompt": {
                "filename": PERSONA_PROMPT,
                "kwargs": {
                    "persona_filename": persona_file,
                },
            }
        },
    }
    agent = ScienceHandsAgent(
        role=ROLE,
        execution_environment="default",
        agent_config=cfg,
    )
    prompt_path, kwargs = agent._build_prompt()
    return render_template(
        prompt_dir=os.path.dirname(prompt_path),
        template_name=os.path.basename(prompt_path),
        **kwargs,
    )


def test_persona_files_present() -> None:
    """Sanity: every persona the tests reference exists on disk in the new dir."""
    for name in PERSONA_MARKERS:
        assert (PERSONA_DIR / name).is_file(), f"missing persona file {name}"


@pytest.mark.parametrize("persona_file, marker", sorted(PERSONA_MARKERS.items()))
def test_selected_persona_text_is_in_system_prompt(persona_file: str, marker: str) -> None:
    """The distinctive text of the SELECTED persona appears in the rendered prompt."""
    rendered = _render_with_persona(persona_file).lower()
    assert "<persona>" in rendered, "persona block was not included at all"
    assert marker.lower() in rendered, (
        f"selected persona {persona_file!r} did not inject its marker {marker!r}"
    )


@pytest.mark.parametrize("persona_file", sorted(PERSONA_MARKERS))
def test_other_personas_text_absent_when_not_selected(persona_file: str) -> None:
    """Swapping the persona swaps the text: every OTHER persona's marker must be
    absent when ``persona_file`` is the one selected. Proves the include is driven
    by the selection, not that all personas leak in."""
    rendered = _render_with_persona(persona_file).lower()
    for other_file, other_marker in PERSONA_MARKERS.items():
        if other_file == persona_file:
            continue
        assert other_marker.lower() not in rendered, (
            f"persona {other_file!r} marker {other_marker!r} leaked into the prompt "
            f"when {persona_file!r} was selected"
        )


def test_persona_filename_resolves_under_role_personas_dir() -> None:
    """Regression guard for the move out of shared/: _build_prompt must resolve
    persona_filename under prompts/<role>/personas/, not prompts/shared/."""
    cfg = {
        "role": ROLE,
        "default": {
            "system_prompt": {
                "filename": PERSONA_PROMPT,
                "kwargs": {"persona_filename": "persona_professor_pi.aa.j2"},
            }
        },
    }
    agent = ScienceHandsAgent(role=ROLE, execution_environment="default", agent_config=cfg)
    _, kwargs = agent._build_prompt()
    resolved = kwargs["persona_filename"]
    assert resolved.endswith(
        f"/agents/prompts/{ROLE}/personas/persona_professor_pi.aa.j2"
    ), resolved
    assert "/prompts/shared/persona_" not in resolved


def test_default_shipped_persona_config_renders() -> None:
    """The persona wired in the shipped level-2 config renders and injects a
    persona block (end-to-end guard on the real config, not a synthetic one)."""
    from sciencehands.common import load_yaml

    cfg_path = (
        Path(__file__).resolve().parents[2]
        / "sciencehands" / "agents" / "config" / ROLE
        / "level2_auto_approve_with_persona.yaml"
    )
    cfg = load_yaml(cfg_path)
    agent = ScienceHandsAgent(role=ROLE, execution_environment="default", agent_config=cfg)
    prompt_path, kwargs = agent._build_prompt()

    # The shipped config selects a real persona file under personas/.
    assert kwargs["persona_filename"].endswith(
        f"/agents/prompts/{ROLE}/personas/persona_professor_pi.aa.j2"
    )
    rendered = render_template(
        prompt_dir=os.path.dirname(prompt_path),
        template_name=os.path.basename(prompt_path),
        **kwargs,
    ).lower()
    assert "<persona>" in rendered
    assert PERSONA_MARKERS["persona_professor_pi.aa.j2"].lower() in rendered
