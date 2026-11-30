from __future__ import annotations

import os
from copy import deepcopy
from pathlib import Path

from sciencehands import paths as sh_paths
from typing import Any

from sciencehands import github_host as ghhost
from sciencehands.github import DEFAULT_GH_TOKEN_FILE, GH_TOKEN_FILE_ENV


def configure_odr_models(
    mcp_config: dict | None,
    *,
    model: str,
    condenser_model: str,
    api_key: str,
    base_url: str | None,
) -> dict | None:
    """Pass resolved ScienceHands LLM settings to the ODR subprocess."""
    if not mcp_config or "odr" not in mcp_config.get("mcpServers", {}):
        return mcp_config
    if not base_url or not api_key:
        raise RuntimeError("ODR requires ScienceHands LLM_API_KEY and LLM_BASE_URL")
    configured = deepcopy(mcp_config)
    server = configured["mcpServers"]["odr"]
    server.setdefault("env", {}).update({
        "LLM_MODEL": model,
        "LLM_CONDENSER_MODEL": condenser_model,
        "LLM_API_KEY": api_key,
        "LLM_BASE_URL": base_url,
    })
    return configured


# The agent-server container's view of a checkout, when the runner mounts one
# (base_runner._developer_overlay_resources): the checkout's sciencehands/ at the
# overlay root, and its thes_mcp/ separately, since team installs put MCP servers
# such as HPC in thes_mcp/ beside sciencehands/, not inside it.
CONTAINER_DEVELOPER_OVERLAY_ROOT = "/workspace/sciencehands_overlay"
CONTAINER_MCP_OVERLAY_ROOT = "/workspace/sciencehands_mcp_overlay"


def mcp_root_for(package_root: str) -> str:
    """The ``thes_mcp/`` directory that goes with ``package_root``.

    This is what ``{mcp_root}`` in an MCP launch command resolves to. With the
    checkout overlay mounted it is the separate ``thes_mcp/`` mount. Otherwise it
    sits beside the package: ``<checkout>/thes_mcp`` on the host, and
    ``/tmp/sciencehands/thes_mcp`` in the image.
    """
    if not package_root:
        return ""
    if package_root.rstrip("/") == CONTAINER_DEVELOPER_OVERLAY_ROOT:
        return CONTAINER_MCP_OVERLAY_ROOT
    return str(Path(package_root).parent / "thes_mcp")


class _SafeFormatDict(dict):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def _gh_token_file() -> str:
    """Which rotating-token path MCP servers should trust.

    The advisor's runner points this at a nonexistent file so its own PAT wins
    over the bot's installation token; everyone else keeps rotation.
    """
    return (os.environ.get(GH_TOKEN_FILE_ENV) or "").strip() or DEFAULT_GH_TOKEN_FILE


def _github_host_env() -> dict[str, str]:
    """The host settings MCP servers need to reach the right GitHub.

    The MCP SDK starts stdio servers with only HOME, PATH and a few other basics
    plus the server's own ``env``, and the image's ~/.bashrc stops early for the
    non-interactive ``bash -lc`` that launches them. So the host must be passed
    here, or the GitHub tools fall back to api.github.com. Empty on github.com
    (unless the API base is overridden), so those configs are unchanged. No
    tokens: the servers read the rotating token file.
    """
    env = ghhost.gh_cli_env(None)
    api_base = os.environ.get(ghhost.API_BASE_ENV)
    if api_base:
        env[ghhost.API_BASE_ENV] = api_base
    return env


def _with_github_host(mcp_servers: dict) -> dict:
    """Add the host settings to every stdio server, keeping keys it sets itself."""
    host_env = _github_host_env()
    if not host_env:
        return mcp_servers
    for server in mcp_servers.values():
        if isinstance(server, dict) and server.get("command"):
            server["env"] = {**host_env, **(server.get("env") or {})}
    return mcp_servers


def _format_placeholders(value: Any, replacements: dict[str, str]) -> Any:
    if isinstance(value, dict):
        return {k: _format_placeholders(v, replacements) for k, v in value.items()}
    if isinstance(value, list):
        return [_format_placeholders(v, replacements) for v in value]
    if isinstance(value, str):
        return value.format_map(_SafeFormatDict(replacements))
    return value


def build_mcp_config_agent(
    agent_config: dict,
    execution_environment: str,
    project_root: str = "",
    identity: str = "",
    package_root: str = "",
) -> dict:
    """Build MCP config for a top-level role agent from role YAML config."""
    role = agent_config.get("role")
    template = deepcopy(agent_config.get(execution_environment, {}))
    if not template:
        raise RuntimeError(
            f"MCP execution_environment '{execution_environment}' not found for role '{role}' in config {agent_config}"
        )
    # if mcpServers is None, replace with {}
    template["mcpServers"] = template.get("mcpServers") or {}

    paths = agent_config.get("paths", {})
    workspace_root = str(Path(project_root).parent) if project_root else ""
    secrets_env = _format_placeholders(
        paths.get("secrets_env", ""),
        {"project_root": project_root, "workspace_root": workspace_root},
    )

    # Optional per-execution_environment tool ablation: a top-level `ablate:` list of tool
    # names becomes a `--ablate a,b,c` flag substituted into each server's
    # launch command via the `{ablate_args}` placeholder (empty when unset).
    ablate = template.get("ablate") or []
    if isinstance(ablate, str):
        ablate = [ablate]
    ablate_args = "--ablate " + ",".join(str(a) for a in ablate) if ablate else ""

    replacements = {
        "project_root": project_root,
        "workspace_root": workspace_root,
        "agent_name": role.capitalize(),
        "secrets_env": secrets_env,
        "ablate_args": ablate_args,
        "identity": identity or "",
        "gh_token": os.environ.get("GH_TOKEN", ""),
        "gh_token_file": _gh_token_file(),
        "package_root": package_root,
        "mcp_root": mcp_root_for(package_root),
        # This deployment's own directory, for components that are provisioned
        # separately rather than shipped in the wheel — the ODR venv above all,
        # which cannot live inside a wheel at all.
        "sciencehands_home": str(sh_paths.sciencehands_home()),
    }
    configured = _format_placeholders(template, replacements)
    _with_github_host(configured["mcpServers"])
    return configured


def build_mcp_config_subagent(
    agent_config: dict,
    mcp_servers: dict,
    project_root: str = "",
    package_root: str = "",
) -> dict:
    """Build an MCP config from an explicit subagent ``mcpServers`` mapping."""
    role = agent_config.get("role")
    paths = agent_config.get("paths", {})
    secrets_env = paths.get("secrets_env", "")
    workspace_root = str(Path(project_root).parent) if project_root else ""
    replacements = {
        "project_root": project_root,
        "workspace_root": workspace_root,
        "agent_name": role.capitalize(),
        "secrets_env": secrets_env,
        "ablate_args": "",
        "identity": "",
        "gh_token_file": _gh_token_file(),
        "package_root": package_root,
        "mcp_root": mcp_root_for(package_root),
    }
    return {
        "mcpServers": _with_github_host(
            _format_placeholders(deepcopy(mcp_servers), replacements)
        )
    }
