#!/usr/bin/env bash
set -euo pipefail

SECRETS_FILE="${SECRETS_FILE:-$(pwd)/secrets.env}"

echo "Create secrets file: $SECRETS_FILE"
read -r -p "AWS profile (e.g., theseus-llm-developer-jwillard): " THE_AWS_PROFILE
read -r -p "AWS region  (e.g., us-east-1): " AWS_REGION_NAME
read -r -p "AWS model  (e.g., anthropic.claude-3.5-sonnet-20241022): " AWS_MODEL_ID
read -r -p "AZURE OpenAI API key: " AZURE_OPENAI_KEY
read -r -p "AZURE OpenAI endpoint (e.g., https://your-resource.openai.azure.com/): " AZURE_OPENAI_ENDPOINT
read -r -p "Litellm api key : " LITELLM_MASTER_KEY
read -r -s -p "Langsmith API Key  (input hidden): " LANGSMITH_API_KEY
echo
# GPT Researcher / Deep Research tool configuration
read -r -p "Fast LLM (e.g., bedrock:anthropic.claude-3-5-sonnet-20241022-v2:0): " FAST_LLM
read -r -p "Smart LLM (e.g., bedrock:anthropic.claude-3-5-sonnet-20241022-v2:0): " SMART_LLM
read -r -p "Embedding model (e.g., bedrock:amazon.titan-embed-text-v2:0): " EMBEDDING
read -r -p "Tavily API key: " TAVILY_API_KEY

# Optional quick sanity for inputs
if [[ -z "${THE_AWS_PROFILE}" || -z "${AWS_REGION_NAME}" || -z "${AWS_MODEL_ID}" ]]; then
  echo "All inputs are required."; exit 1
fi

# Ensure SSO session is valid
if ! aws sts get-caller-identity --profile "$THE_AWS_PROFILE" >/dev/null 2>&1; then
  echo "Running 'aws sso login --profile $THE_AWS_PROFILE'..."
  aws sso login --profile "$THE_AWS_PROFILE"
fi

# Write static values first (with export so the file is source-able). No GitHub
# token: agents act as the GitHub App, whose token the daemon mints itself.
{
  echo "export THE_AWS_PROFILE=${THE_AWS_PROFILE}"
  echo "export AWS_REGION=${AWS_REGION_NAME}"
  echo "export AWS_MODEL_ID=${AWS_MODEL_ID}"
  echo "export AZURE_OPENAI_KEY=${AZURE_OPENAI_KEY}"
  echo "export AZURE_OPENAI_ENDPOINT=${AZURE_OPENAI_ENDPOINT}"
  echo "export LITELLM_MASTER_KEY=${LITELLM_MASTER_KEY}"
  echo "export LANGSMITH_API_KEY=${LANGSMITH_API_KEY}"
  echo "export FAST_LLM=${FAST_LLM}"
  echo "export SMART_LLM=${SMART_LLM}"
  echo "export EMBEDDING=${EMBEDDING}"
  echo "export TAVILY_API_KEY=${TAVILY_API_KEY}"
} > "$SECRETS_FILE"

# Append current temporary AWS creds for the profile (already 'export VAR=...')
aws configure export-credentials --profile "$THE_AWS_PROFILE" --format env >> "$SECRETS_FILE"

chmod 600 "$SECRETS_FILE"
echo "✅ Created $SECRETS_FILE with static values and current AWS credentials."

# If the script is being sourced, also apply to current shell
if [[ "${BASH_SOURCE[0]}" != "${0}" ]]; then
  # ensure exports take effect even if some lines omit 'export'
  set -a
  # shellcheck disable=SC1090
  source "$SECRETS_FILE"
  set +a
  echo "✅ Exported secrets into current shell."
else
  echo "ℹ️ To load into your current shell now: 'source \"$SECRETS_FILE\"'"
fi
