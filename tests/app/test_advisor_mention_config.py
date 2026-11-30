"""The simulated research advisor must not answer the coadvisor's handle.

``app.main`` takes the mention from ``--mention``, then the role config's
``mention`` key, then ``SCIENCEHANDS_MENTION``, then ``@sciencehands``. If an
advisor config loses its ``mention`` key, the advisor daemon listens for
``@sciencehands`` and answers every coadvisor mention as well.
"""

from __future__ import annotations

import pytest

from sciencehands.app.app import MENTION_DEFAULT
from sciencehands.app.role_config import load_role_config, role_config_path

ADVISOR = "simulated_research_advisor"
CONFIGS = sorted(p.name for p in role_config_path(ADVISOR, "x").parent.glob("*.yaml"))


def test_advisor_configs_found() -> None:
    assert CONFIGS


@pytest.mark.parametrize("filename", CONFIGS)
def test_advisor_config_sets_its_own_mention(filename: str) -> None:
    cfg, _ = load_role_config(ADVISOR, filename)
    assert cfg.get("mention") == "@alex"
    assert cfg["mention"] != MENTION_DEFAULT
