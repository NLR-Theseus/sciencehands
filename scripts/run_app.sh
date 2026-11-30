#!/usr/bin/env bash
# Deprecated: use `sciencehands start` — it takes the same flags.
#
# The settings that used to be edited into this file now live in a settings file
# outside the repo. Run `sciencehands init` once to write it, or see
# docs/sciencehands/app.md#settings-and-sciencehands-start. Anything already
# exported in your shell still takes precedence, so an existing wrapper script
# that exports variables and then calls this one keeps working.
set -euo pipefail
echo "[run_app.sh] deprecated: use 'sciencehands start' (same flags)" >&2
exec python -m sciencehands.cli start "$@"
