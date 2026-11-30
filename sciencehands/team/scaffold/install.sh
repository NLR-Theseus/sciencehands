#!/usr/bin/env bash
# Install the ScienceHands team-management GitHub Action and its supporting
# scripts into a target repo, on a dedicated branch, and open a PR.
#
# This runs INSIDE the agent container, against the repo cloned at
# /workspace/project/<repo_name>. It is invoked once at coadvisor session
# startup (see sciencehands/app/team_setup.py) when the role config has
# `enable_team_management: true`.
#
# Idempotent and side-effect-safe:
#   * does nothing if the workflow already exists on the default branch
#   * does nothing if an open setup PR is already pending review
#   * never clobbers a file the repo already has (cp -n)
#   * always leaves the working tree back on the default branch
#
# The workflow only becomes ACTIVE once the PR is merged to the default
# branch — GitHub runs workflows from the default branch only. That is
# intentional: roster automation is opt-in via human review.
set -uo pipefail

REPO_NAME="${1:?usage: install.sh <repo_name>}"
# Defaults to the in-container clone path; overridable for out-of-container tests.
REPO_DIR="${SCIENCEHANDS_TEAM_REPO_DIR:-/workspace/project/${REPO_NAME}}"

# Directory layout (mounted at /workspace/team_scaffold -> sciencehands/team):
#   <mount>/roster.json                 seed team.json
#   <mount>/scaffold/install.sh         this script
#   <mount>/scaffold/workflows/...      render_team.yaml
#   <mount>/scaffold/scripts/...        python helpers
SCAFFOLD_DIR="$(cd "$(dirname "$0")" && pwd)"
TEAM_DIR="$(dirname "$SCAFFOLD_DIR")"

BRANCH="sciencehands/team-setup"
WORKFLOW_REL=".github/workflows/render_team.yaml"

cd "$REPO_DIR" 2>/dev/null || { echo "[team-setup] repo dir $REPO_DIR not found; skipping."; exit 0; }

DEFAULT_BRANCH="$(git symbolic-ref --short refs/remotes/origin/HEAD 2>/dev/null | sed 's#^origin/##')"
DEFAULT_BRANCH="${DEFAULT_BRANCH:-main}"

# Always hand the repo back on the default branch so the agent starts clean,
# no matter where this script exits.
restore_default() { git checkout "$DEFAULT_BRANCH" --quiet 2>/dev/null || true; }
trap restore_default EXIT

# 1) Already installed on the default branch? Nothing to do.
if git cat-file -e "origin/${DEFAULT_BRANCH}:${WORKFLOW_REL}" 2>/dev/null; then
  echo "[team-setup] ${WORKFLOW_REL} already present on ${DEFAULT_BRANCH}; nothing to install."
  exit 0
fi

# 2) Is a setup PR already OPEN (pending review)? Then leave it. A merged or
#    closed PR does NOT count: since the workflow isn't on the default branch
#    (checked above), we still need a fresh PR even if a stale branch lingers.
if command -v gh >/dev/null 2>&1; then
  OPEN_PR="$(gh pr list --head "$BRANCH" --state open --json url --jq '.[0].url // ""' 2>/dev/null)"
  if [ -n "$OPEN_PR" ]; then
    echo "[team-setup] open setup PR already pending: ${OPEN_PR}"
    echo "[team-setup] ACTION REQUIRED: merge this PR to enable ScienceHands — the team workflow only runs once it is on ${DEFAULT_BRANCH}."
    exit 0
  fi
fi

# 3) Branch off the default branch.
git fetch origin "$DEFAULT_BRANCH" --quiet 2>/dev/null
if ! git checkout -B "$BRANCH" "origin/${DEFAULT_BRANCH}" --quiet 2>/dev/null; then
  echo "[team-setup] could not create branch ${BRANCH} off origin/${DEFAULT_BRANCH}; skipping."
  exit 0
fi

# 4) Copy assets into place without overwriting anything the repo already has.
mkdir -p .github/workflows scripts
cp -n "${SCAFFOLD_DIR}/workflows/render_team.yaml" "${WORKFLOW_REL}"
# GitHub Enterprise Server has no hosted runners, so the shipped
# `runs-on: ubuntu-latest` would queue forever there. SCIENCEHANDS_TEAM_RUNS_ON
# names the deployment's own runner label (a scale-set name such as
# theseus-runners, or a YAML list like "[self-hosted, linux]"). Unset or
# ubuntu-latest leaves the shipped line alone. The file is always our fresh copy
# here: step 1 exits when the repo already carries the workflow.
RUNS_ON="${SCIENCEHANDS_TEAM_RUNS_ON:-}"
if [ -n "$RUNS_ON" ] && [ "$RUNS_ON" != "ubuntu-latest" ]; then
  python3 - "$WORKFLOW_REL" "$RUNS_ON" <<'PY'
import re, sys
path, label = sys.argv[1], sys.argv[2]
text = open(path, encoding="utf-8").read()
text, n = re.subn(r"^(\s*runs-on:\s*).*$", lambda m: m.group(1) + label, text, count=1, flags=re.M)
open(path, "w", encoding="utf-8").write(text)
print(f"[team-setup] workflow runs-on: {label}" if n else "[team-setup] no runs-on line found; workflow left unchanged")
PY
fi
for f in render_team_md.py sync_team_discussion.py sync_issue_assignments.py; do
  cp -n "${SCAFFOLD_DIR}/scripts/${f}" "scripts/${f}"
done
# Seed team.json only if the repo has none. Generate it from the repo's actual
# collaborators (coadvisor + one Contributor row per human, each with their
# github_id); fall back to the packaged demo roster if generation fails.
if [ ! -f team.json ]; then
  SLUG="$(git remote get-url origin 2>/dev/null | sed -E 's#^[A-Za-z+]+://([^/@]+@)?[^/]+/##; s#^[^@/]+@[^:/]+:##; s#\.git$##')"
  if [ -n "$SLUG" ] && python3 "${SCAFFOLD_DIR}/scripts/gen_team_json.py" "$SLUG" team.json; then
    :
  else
    echo "[team-setup] team.json generation failed; using packaged roster seed."
    cp "${TEAM_DIR}/roster.json" team.json
  fi
fi

# Pre-render TEAM.md and ensure team_plan.md exists so the setup PR lands the repo
# already rendered. The post-merge workflow then has nothing to commit for these —
# important when the default branch is protected and the bot's push is rejected.
SLUG="${SLUG:-$(git remote get-url origin 2>/dev/null | sed -E 's#^[A-Za-z+]+://([^/@]+@)?[^/]+/##; s#^[^@/]+@[^:/]+:##; s#\.git$##')}"
python3 scripts/render_team_md.py team.json TEAM.md "$SLUG" 2>/dev/null \
  || echo "[team-setup] TEAM.md render skipped (will render on first workflow run)."
[ -f team_plan.md ] || : > team_plan.md

# 5) Stage and bail out cleanly if there is nothing new to commit.
git add "${WORKFLOW_REL}" \
        scripts/render_team_md.py \
        scripts/sync_team_discussion.py \
        scripts/sync_issue_assignments.py \
        team.json TEAM.md team_plan.md 2>/dev/null
if git diff --cached --quiet; then
  echo "[team-setup] all scaffold files already present; nothing to commit."
  exit 0
fi

git -c user.name='ScienceHands Agent' \
    -c user.email='sciencehands@noreply.github.com' \
    commit -m "sciencehands: install team-management workflow and scripts" --quiet

# 6) Push. Force-push because a stale setup branch from a prior incomplete run
#    may linger on origin (we only reach here when no OPEN PR references it).
#    Requires the App's Workflows: write permission (pushing files under
#    .github/workflows/ is otherwise rejected by GitHub).
#    The push's output is shown only when it fails: on success it is git's
#    progress plus GitHub's "Create a pull request ... by visiting" hint, which
#    step 7 makes redundant by opening the PR itself.
if ! PUSH_OUT="$(git push -u --force origin "$BRANCH" 2>&1)"; then
  printf '%s\n' "$PUSH_OUT"
  echo "[team-setup] push failed — the App likely lacks the Workflows: write permission."
  echo "[team-setup] grant Workflows and Contents write (\`sciencehands github-app check\`) and re-run, or install the workflow manually."
  exit 0
fi

echo "[team-setup] pushed ${BRANCH}."

# 7) Open a PR (best effort; the branch is already pushed regardless).
PR_BODY="Adds the team-roster GitHub Action (\`${WORKFLOW_REL}\`) and supporting scripts so the ScienceHands coadvisor can maintain \`team.json\` and the pinned \"Team Roster and Discussion\" thread. \`TEAM.md\` and \`team_plan.md\` are pre-rendered here so the first workflow run has nothing to commit.

**This automation is inactive until merged.** GitHub only runs workflows from the default branch, so the roster render/sync starts working once this PR lands on \`${DEFAULT_BRANCH}\`. Review the seeded \`team.json\` and merge to enable team management.

**Team Renderer App.** The workflow commits the generated roster files to \`${DEFAULT_BRANCH}\` and updates the pinned team discussion as the *ScienceHands Team Renderer* GitHub App, a separate identity from the agents' App, which stays subject to branch protection. \`sciencehands github-app create --renderer\` creates it: you click Create and Install, and the command stores \`TEAM_RENDER_APP_ID\` and \`TEAM_RENDER_APP_PRIVATE_KEY\` as Actions secrets (at org level in an organization, on this repo on a personal account) and adds the App to the bypass list of rulesets that require pull requests. Without those secrets the workflow fails with a message saying so. To add the bypass by hand: Settings → Rules → Rulesets → the ruleset → Bypass list → Add bypass → the App, set to *Always allow*."

# No OPEN PR exists for this branch (checked in step 2), so create a fresh one.
# A previously closed/merged PR for the same branch does not block this.
if command -v gh >/dev/null 2>&1; then
  PR_OUT="$(gh pr create --base "$DEFAULT_BRANCH" --head "$BRANCH" \
        --title "Set up ScienceHands team management" --body "$PR_BODY" 2>&1)"
  PR_RC=$?
  PR_URL="$(printf '%s\n' "$PR_OUT" | grep -Eo 'https://[^ ]+/pull/[0-9]+' | head -1)"
  if [ "$PR_RC" -eq 0 ] && [ -n "$PR_URL" ]; then
    echo "[team-setup] opened setup PR: ${PR_URL}"
    echo "[team-setup] ACTION REQUIRED: merge this PR to enable ScienceHands — the team workflow only runs once it is on ${DEFAULT_BRANCH}."
  else
    echo "[team-setup] gh pr create failed; branch ${BRANCH} is pushed — open the PR manually."
    printf '%s\n' "$PR_OUT"
  fi
else
  echo "[team-setup] gh CLI unavailable; branch ${BRANCH} is pushed — open the PR manually."
fi

echo "[team-setup] done."
