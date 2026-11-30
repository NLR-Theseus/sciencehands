# #!/usr/bin/env bash
# set -euo pipefail

# SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# SECRETS_FILE="$SCRIPT_DIR/../secrets.env"

# if [[ -f "$SECRETS_FILE" ]]; then
#   source "$SECRETS_FILE"
# fi

# OS="$(uname -s)"
# ARCH="$(uname -m)"
# if [[ "$OS" != "Darwin" || "$ARCH" != "arm64" ]]; then
#   echo "ERROR: This script only supports macOS ARM64 (detected: $OS $ARCH)."
#   echo "Download the appropriate binary for your platform from:"
#   echo "  https://github.com/open-telemetry/opentelemetry-collector-releases/releases/tag/v0.149.0"
#   exit 1
# fi

# if [[ ! -f ./otelcol-contrib ]]; then
#   curl -L -o otelcol-contrib.tar.gz \
#     https://github.com/open-telemetry/opentelemetry-collector-releases/releases/download/v0.149.0/otelcol-contrib_0.149.0_darwin_arm64.tar.gz
#   tar xzf otelcol-contrib.tar.gz
#   rm -f otelcol-contrib.tar.gz
# fi

# LANGSMITH_API_KEY="${LANGSMITH_API_KEY:?Set LANGSMITH_API_KEY in secrets.env or environment}" \
#   ./otelcol-contrib --config ./third_party/otel_contrib/otel-collector-config.yaml


set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SECRETS_FILE="$SCRIPT_DIR/../secrets.env"
THIRD_PARTY_DIR="$SCRIPT_DIR/../third_party"
OTELCOL_BIN="$THIRD_PARTY_DIR/otelcol-contrib"
OTELCOL_ARCHIVE="$THIRD_PARTY_DIR/otelcol-contrib.tar.gz"

if [[ -f "$SECRETS_FILE" ]]; then
  source "$SECRETS_FILE"
fi

OS="$(uname -s)"
ARCH="$(uname -m)"
if [[ "$OS" != "Darwin" || "$ARCH" != "arm64" ]]; then
  echo "ERROR: This script only supports macOS ARM64 (detected: $OS $ARCH)."
  echo "Download the appropriate binary for your platform from:"
  echo "  https://github.com/open-telemetry/opentelemetry-collector-releases/releases/tag/v0.149.0"
  echo "Then update the script to use the correct binary."
  exit 1
fi

mkdir -p "$THIRD_PARTY_DIR"

if [[ ! -f "$OTELCOL_BIN" ]]; then
  curl -L -o "$OTELCOL_ARCHIVE" \
    https://github.com/open-telemetry/opentelemetry-collector-releases/releases/download/v0.149.0/otelcol-contrib_0.149.0_darwin_arm64.tar.gz
  tar xzf "$OTELCOL_ARCHIVE" -C "$THIRD_PARTY_DIR"
  rm -f "$OTELCOL_ARCHIVE"
fi

LANGSMITH_API_KEY="${LANGSMITH_API_KEY:?Set LANGSMITH_API_KEY in secrets.env or environment}" \
  "$OTELCOL_BIN" --config "$THIRD_PARTY_DIR/otel_contrib_cfg/otel-collector-config.yaml"