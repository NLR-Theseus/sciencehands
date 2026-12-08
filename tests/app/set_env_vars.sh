# -- GitHub token (set in your environment / secrets.env before sourcing)
export GH_TOKEN="${GH_TOKEN:?Set GH_TOKEN (see secrets.env / README Step 3)}"

# -- OPENHANDS LLM SETTINGS
export LLM_MODEL="litellm_proxy/us.anthropic.claude-sonnet-4-5-20250929-v1:0"
#export LLM_MODEL="litellm_proxy/us.anthropic.claude-haiku-4-5-20251001-v1:0"
export LLM_API_KEY="sk-1234"
export LLM_BASE_URL="http://host.docker.internal:4000/"

# --- SCIENCEHANDS SETTINGS
# Optional: pin an image. Unset, sessions use DEFAULT_AGENT_SERVER_IMAGE
# in sciencehands/settings.py.
# export SCIENCEHANDS_AGENT_SERVER_IMAGE='ghcr.io/nlr-theseus/agent-server-source-theseus:<VERSION>'
export SCIENCEHANDS_AGENT_SERVER_PORT=8017

#export REPO=NLR-Theseus/empty-project-repo