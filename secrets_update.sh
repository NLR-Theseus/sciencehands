#!/usr/bin/env bash
set -euo pipefail

SECRETS_FILE="${SECRETS_FILE:-$(pwd)/secrets.env}"
[[ -f "$SECRETS_FILE" ]] || { echo "Secrets file not found: $SECRETS_FILE"; echo "Run ./secrets_create.sh first."; exit 1; }

# Extract THE_AWS_PROFILE to use for credential refresh (handles lines with or without 'export ')
THE_AWS_PROFILE="$(grep -E '^[[:space:]]*(export[[:space:]]+)?THE_AWS_PROFILE=' "$SECRETS_FILE" | head -n1 | cut -d= -f2- || true)"
if [[ -z "$THE_AWS_PROFILE" ]]; then
  echo "THE_AWS_PROFILE missing in $SECRETS_FILE. Recreate with ./secrets_create.sh"
  exit 1
fi

# Ensure SSO session is valid
if ! aws sts get-caller-identity --profile "$THE_AWS_PROFILE" >/dev/null 2>&1; then
  echo "Running 'aws sso login --profile $THE_AWS_PROFILE'..."
  aws sso login --profile "$THE_AWS_PROFILE"
fi

tmp="$(mktemp)"; trap 'rm -f "$tmp"' EXIT

# Backup
cp -a "$SECRETS_FILE" "$SECRETS_FILE.bak.$(date +%s)"

# Filter out AWS credential lines and write to temp file
grep -vE '^[[:space:]]*(export[[:space:]]+)?(AWS_ACCESS_KEY_ID|AWS_SECRET_ACCESS_KEY|AWS_SESSION_TOKEN|AWS_CREDENTIAL_EXPIRATION)=' "$SECRETS_FILE" > "$tmp"

# Append fresh AWS credentials (already formatted as 'export VAR=...')
aws configure export-credentials --profile "$THE_AWS_PROFILE" --format env >> "$tmp"

# Atomic replace
mv "$tmp" "$SECRETS_FILE"

chmod 600 "$SECRETS_FILE"

echo "🔄 Refreshed AWS credentials in $SECRETS_FILE (all other values preserved)."

# If the script is being sourced, also apply to current shell
if [[ "${BASH_SOURCE[0]}" != "${0}" ]]; then
  set -a
  # shellcheck disable=SC1090
  source "$SECRETS_FILE"
  set +a
  echo "✅ Exported refreshed credentials into current shell."
else
  echo "ℹ️ To load into your current shell now: 'source \"$SECRETS_FILE\"'"
fi
