#!/usr/bin/env bash
set -euo pipefail

# If GH_TOKEN not set, fall back to GITHUB_TOKEN_AGENT
if [[ -z "${GH_TOKEN:-}" ]]; then
    export GH_TOKEN="${GITHUB_TOKEN_AGENT:?Set GH_TOKEN or GITHUB_TOKEN_AGENT}"
fi

# -- GITHUB SETTINGS
export GITHUB_TOKEN=$GH_TOKEN

# -- OPENHANDS LLM SETTINGS
export LLM_MODEL="${LLM_MODEL:-litellm_proxy/gpt-5-mini}"
export LLM_API_KEY="${LLM_API_KEY:-sk-1234}"
export LLM_BASE_URL="${LLM_BASE_URL:-http://host.docker.internal:4000/}"

#
# --- SCIENCEHANDS SETTINGS
# Optional: pin an image. Unset, sessions use DEFAULT_AGENT_SERVER_IMAGE
# in sciencehands/settings.py.
# export SCIENCEHANDS_AGENT_SERVER_IMAGE='ghcr.io/nlr-theseus/agent-server-source-theseus:<VERSION>'
export SCIENCEHANDS_TEAM_RENDER_APP_ID='4089411'
# Optional admin-scoped token used ONLY for the team-render ruleset-bypass write
# at daemon init, so the agent-shared GH_TOKEN can stay non-admin.
export SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN="${SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN:-}"

export SCIENCEHANDS_AGENT_SERVER_PORT=8010
export SCIENCEHANDS_RUN_ROOT="$HOME/.sciencehands_runs"

# --- MULTI-AGENT SETTINGS
export SCIENCEHANDS_MAX_COSOLVERS=1
export SCIENCEHANDS_SESSION_REGISTRY="$HOME/.sciencehands_sessions.json"
export SCIENCEHANDS_RUNNER_SCRIPT="$(cd "$(dirname "$0")" && pwd)/../sciencehands/app/base_runner.py"

# Per-tool MCP execution timeout (seconds). Overrides openhands-sdk's 300s default.
# Forwarded into the agent-server container (see base_runner.py forward_env) and
# read by the patched openhands.sdk.mcp.tool inside the image (see docker/Dockerfile).
# Raise for long-running tools like ODR.
export MCP_TOOL_TIMEOUT_SECONDS="${MCP_TOOL_TIMEOUT_SECONDS:-3600}"
export SCIENCEHANDS_CONDENSER_MAX_SIZE_OVERRIDE="${SCIENCEHANDS_CONDENSER_MAX_SIZE_OVERRIDE:-40}"

# Ensure tmux is available
if ! command -v tmux &>/dev/null; then
    echo "ERROR: tmux is required but not installed."
    exit 1
fi


# Ensure Docker is running
if ! docker info &>/dev/null; then
    echo "ERROR: Docker is not running. Please start Docker and try again."
    exit 1
fi

python ./sciencehands/app/app.py --repo NLR-Theseus/discoverybench_assistant_testing --dry-run "$@"