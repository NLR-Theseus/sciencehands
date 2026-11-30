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


export OTEL_EXPORTER_OTLP_TRACES_ENDPOINT="https://langsmith.stratus.nlr.gov/api/v1/otel/v1/traces"

# unset OTEL_EXPORTER_OTLP_TRACES_ENDPOINT
# export OTEL_EXPORTER_OTLP_ENDPOINT="https://langsmith.stratus.nlr.gov/api/v1/otel"

export OTEL_EXPORTER_OTLP_TRACES_HEADERS="x-api-key=${LANGSMITH_API_KEY:?Set LANGSMITH_API_KEY for OTEL export},Langsmith-Project=theseus"
export OTEL_EXPORTER_OTLP_TRACES_PROTOCOL='http/protobuf'
export OTEL_SERVICE_NAME='openhands'
# export LANGSMITH_ENDPOINT="https://langsmith.stratus.nlr.gov/api/v1"
# export LANGSMITH_TRACING=true
# export LANGSMITH_WORKSPACE_ID="52818fc1-284d-48c3-ab08-2592817a5072"
# export LANGSMITH_API_KEY="$LANGSMITH_API_KEY"
# export LANGSMITH_PROJECT="theseus"