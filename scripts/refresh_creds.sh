#!/usr/bin/env bash
# refresh_creds.sh — apply AWS creds from the drop file into secrets.env and (re)start litellm.
#
# Contains NO secrets. Live creds live ONLY in the external drop file (chmod 600):
#     $HOME/.sciencehands_aws.env
# You paste your 3 `export AWS_...` lines into that file; this script does the rest.
# Run once each cycle after pasting fresh creds into that file (alias: sh-refresh).
#
# Because FoamAgent + the agent brains all route through litellm, refreshing litellm
# is the ONLY restart needed — no container is recreated, the running job keeps going.
set -uo pipefail

REPO="${SCIENCEHANDS_REPO:-/work/science_hands_rabi_branch}"
DROP="${AWS_CREDS_DROP:-$HOME/.sciencehands_aws.env}"
SECRETS="$REPO/secrets.env"
LITELLM_LOG="/tmp/litellm.log"
LOG="$HOME/.sciencehands_creds_refresh.log"

ts(){ date '+%Y-%m-%dT%H:%M:%S'; }
log(){ echo "[$(ts)] $*" | tee -a "$LOG"; }

[ -f "$DROP" ] || { log "ERROR: drop file $DROP missing"; exit 1; }

# Load pasted export-style creds WITHOUT echoing values (set -a exports plain KEY=val too).
set -a; source "$DROP" 2>/dev/null; set +a
if [ -z "${AWS_ACCESS_KEY_ID:-}" ] || [ -z "${AWS_SECRET_ACCESS_KEY:-}" ] || [ -z "${AWS_SESSION_TOKEN:-}" ]; then
  log "no valid AWS_* lines in $DROP yet"; exit 1
fi
export AWS_DEFAULT_REGION="${AWS_DEFAULT_REGION:-us-west-2}" AWS_REGION="${AWS_REGION:-us-west-2}"

# Verify BEFORE touching litellm — never bounce it onto dead creds.
if ! aws sts get-caller-identity >/dev/null 2>&1; then
  log "ERROR: aws sts get-caller-identity failed — creds invalid/expired; litellm left running as-is"; exit 2
fi

# Splice the 3 AWS lines into secrets.env in place (no values printed; preserves set -a wrapping).
python3 - "$SECRETS" <<'PY'
import os, sys
keys = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
p = sys.argv[1]
lines = open(p).read().splitlines(); seen = set(); out = []
for ln in lines:
    k = ln.split("=", 1)[0].strip() if "=" in ln else None
    if k in keys: out.append(f"{k}={os.environ[k]}"); seen.add(k)
    else: out.append(ln)
for k in (k for k in keys if k not in seen):
    i = next((i for i, l in enumerate(out) if l.strip() == "set +a"), len(out)); out.insert(i, f"{k}={os.environ[k]}")
open(p, "w").write("\n".join(out) + "\n")
PY
log "secrets.env AWS lines updated (values not shown)"

# (Re)start litellm on :4000 with the fresh creds. Brief blip; the agent SDK retries cover it.
lsof -ti tcp:4000 2>/dev/null | xargs -r kill -9 || true
sleep 1
( cd "$REPO" && source .venv/bin/activate && nohup litellm --config litellm/config.yaml --port 4000 >"$LITELLM_LOG" 2>&1 & )
sleep 6
if lsof -ti tcp:4000 >/dev/null 2>&1; then
  log "litellm (re)started on :4000 with fresh creds  OK"
else
  log "WARN: litellm not listening on :4000 — check $LITELLM_LOG"; exit 3
fi
