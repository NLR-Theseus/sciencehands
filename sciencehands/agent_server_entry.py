"""Agent-server entrypoint used inside the container (see docker/Dockerfile).

In docker mode a cosolver runs as a ``RemoteConversation`` whose agent loop
(and its ``DelegateTool``) executes inside the agent-server *container* process.
OpenHands does not transfer the sub-agent registry to the remote, so
``register_agent(...)`` called on the host (base_runner -> ScienceHandsAgent.create)
is a no-op for the container. This hook runs INSIDE the agent-server process at
startup and registers the cosolver's sub-agents into the registry the delegate executor actually reads, so
``delegate.spawn(agent_types=['cfd_worker'])`` resolves.

Registers the ScienceHands cosolver sub-agents in THIS process, then hands off to
the OpenHands agent-server in the SAME process (via ``runpy``) so the
registration persists into the running server. Running the server in a separate
process (e.g. a shell wrapper) would NOT work -- the delegate registry is a
process-global, so registration must happen in the server's own process.
"""
import json
import os
import runpy
from importlib.resources import files
from pathlib import Path
from sciencehands import settings

from sciencehands.openhands_patches import (
    apply_mcp_data_envelope_unwrap,
    apply_runtime_status,
    apply_odr_usage_accounting,
    apply_llm_restore_metrics_telemetry_sync,
    apply_llm_registry_telemetry_callbacks
)

ACTIVE_TEAM_FILENAME = "_active_team.json"
CONTAINER_DEVELOPER_OVERLAY_ROOT = Path("/workspace/sciencehands_overlay")


def _select_package_root(
    default_pkg: Path,
    overlay_root: Path = CONTAINER_DEVELOPER_OVERLAY_ROOT,
) -> Path:
    """Prefer the mounted developer overlay when it contains agent configs."""
    if (overlay_root / "agents" / "config" / "cosolver").is_dir():
        return overlay_root.resolve()
    return default_pkg.resolve()


def _resolve_cosolver_role_config(pkg: Path) -> str:
    """Resolve the cosolver role config from the selected package root.

    In Developer overlay mode, ``pkg`` is the mounted overlay package root. In a
    generic no-team run, it is the image's built-in package root and this falls
    back to ``default.yaml``.
    """
    active_team_path = pkg / ACTIVE_TEAM_FILENAME
    if active_team_path.is_file():
        try:
            active_team = json.loads(active_team_path.read_text(encoding="utf-8"))
            if active_team.get("role") == "cosolver" and active_team.get("role_config"):
                return active_team["role_config"]
        except (OSError, ValueError):
            pass
    return "default.yaml"


def register_cosolver_subagents() -> None:
    """Register the cosolver's sub-agents into the in-process delegate registry.

    Called once at agent-server startup (see ``agent_server_entry.py``).
    Best-effort: logs and swallows any error so the server always boots.
    """
    try:
        from sciencehands.common import load_yaml
        # Import ScienceHandsSummarizingCondenser so CondenserBase's
        # DiscriminatedUnionMixin knows the subclass when deserializing
        # remote Agent specs inside the agent-server container.
        from sciencehands.agents import (
            ScienceHandsAgent,
            ScienceHandsSummarizingCondenser,  # noqa: F401
        )

        default_pkg = Path(str(files("sciencehands"))).resolve()
        pkg = _select_package_root(default_pkg)
        cfg_path = pkg / "agents" / "config" / "cosolver" / _resolve_cosolver_role_config(pkg)
        cfg = load_yaml(cfg_path)

        ag = ScienceHandsAgent(
            role="cosolver",
            execution_environment="default",
            agent_config=cfg,
            project_root="/workspace",
            docker_volume=str(pkg),
            host_root=pkg,
        )
        ag._register_subagents_from_config()

        try:
            from openhands.sdk.subagent import get_factory_info

            print(
                "[sciencehands-hook] registered cosolver sub-agents:\n"
                + get_factory_info(),
                flush=True,
            )
        except Exception:
            pass
    except Exception as e:  # never block the server from booting
        import traceback

        print(
            f"[sciencehands-hook] register_cosolver_subagents FAILED: {e}",
            flush=True,
        )
        traceback.print_exc()

settings.validate_numeric_values(os.environ)
register_cosolver_subagents()
apply_mcp_data_envelope_unwrap()
apply_runtime_status()
apply_odr_usage_accounting()
apply_llm_restore_metrics_telemetry_sync()
apply_llm_registry_telemetry_callbacks()
runpy.run_module("openhands.agent_server", run_name="__main__", alter_sys=True)
