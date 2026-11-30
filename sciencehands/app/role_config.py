"""Startup-time helpers for loading and validating role config YAML.

The daemon (``sciencehands.app.app``) used to source ``max_cosolvers`` from a
CLI flag / env var. Now it comes exclusively from the main role's YAML in
``sciencehands/agents/config/<role>/<filename>.yaml`` — these helpers do
that load + validation and raise ``SystemExit`` with a clear message on
any problem so the daemon never quietly falls back to an unintended cap.

Note: this is intentionally separate from ``sciencehands.config``. That
module is a runtime singleton for per-project state (repo, slug, project
root, persisted to ``.openhands/sciencehands_config.yaml`` inside a cloned
workspace). What lives here instead is stateless reading of the static,
package-shipped role config that defines how the daemon should behave.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Tuple

from sciencehands.common import load_yaml
from sciencehands.app.data_models import AgentRole

# Resolve sciencehands/agents/config/ relative to this file
# (sciencehands/app/role_config.py -> ../agents/config).
_CONFIG_ROOT = Path(__file__).resolve().parent.parent / "agents" / "config"


def default_role_config_filename(role: str) -> str:
    """Return the default YAML filename for a given main role.

    The simulated research advisor has a dedicated benchmark default
    (``level1_auto_approve.yaml``); all other roles keep the generic
    ``default.yaml`` fallback.
    """
    if role == AgentRole.SIMULATED_RESEARCH_ADVISOR:
        return "level1_auto_approve.yaml"
    return "default.yaml"


def role_config_path(role: str, config_filename: str) -> Path:
    """Where on disk the role config for ``role`` lives."""
    return _CONFIG_ROOT / role / config_filename


def load_role_config(role: str, config_filename: str) -> Tuple[Dict[str, Any], Path]:
    """Load ``sciencehands/agents/config/<role>/<config_filename>``.

    Returns the parsed mapping plus the resolved path (handy for downstream
    error messages). Raises ``SystemExit`` if the file is missing, unreadable,
    or yields anything other than a non-empty mapping.
    """
    path = role_config_path(role, config_filename)
    cfg = load_yaml(path)
    if not isinstance(cfg, dict) or not cfg:
        raise SystemExit(
            f"role config not found or empty: {path}\n"
            f"  expected a YAML mapping for role '{role}' "
            f"(file '{config_filename}')"
        )
    return cfg, path


def require_max_cosolvers(role_config: Dict[str, Any], source_path: Path) -> int:
    """Extract and validate the top-level ``max_cosolvers`` from a role config.

    Strict by design: missing, non-integer, or < 1 all raise ``SystemExit``
    with a message pointing at the file to fix.
    """
    if "max_cosolvers" not in role_config:
        raise SystemExit(
            f"'{source_path}' is missing required top-level key "
            f"'max_cosolvers'.\n"
            f"  add e.g. `max_cosolvers: 6` at the top of the file."
        )
    raw = role_config["max_cosolvers"]
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise SystemExit(f"'max_cosolvers' in {source_path} is not an int: {raw!r}")
    if value < 1:
        raise SystemExit(f"'max_cosolvers' must be >= 1 (got {value}) in {source_path}")
    return value


def load_transcripts_enabled(
    role_config: Dict[str, Any], source_path: Path, default: bool = True
) -> bool:
    """Whether to publish human-readable agent transcripts to GitHub issues.

    On by default: the transcript is how a human sees what agents said to each
    other and what steps a long task is taking, and a feature nobody knows to
    switch on does not get used. Set ``transcripts: false`` for a deployment that
    would rather not have machine-written issues in its repo.
    """
    if "transcripts" not in role_config:
        return default
    raw = role_config["transcripts"]
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str) and raw.strip().lower() in ("true", "false", "yes", "no", "1", "0"):
        return raw.strip().lower() in ("true", "yes", "1")
    raise SystemExit(f"'transcripts' in {source_path} is not a boolean: {raw!r}")


def load_max_swe_agents(
    role_config: Dict[str, Any], source_path: Path, default: int = 4
) -> int:
    """Per-repo cap on live ephemeral swe-agent sessions the coadvisor may spawn.

    Optional (unlike ``max_cosolvers``): absent ⇒ ``default``. ``0`` disables
    swe-agent delegation. A present-but-non-integer or negative value raises
    ``SystemExit``.
    """
    if "max_swe_agents" not in role_config:
        return default
    raw = role_config["max_swe_agents"]
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise SystemExit(f"'max_swe_agents' in {source_path} is not an int: {raw!r}")
    if value < 0:
        raise SystemExit(
            f"'max_swe_agents' must be >= 0 (got {value}) in {source_path}"
        )
    return value
