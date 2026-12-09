# Simulated Research Advisor

The Simulated Research Advisor (`simulated_research_advisor` role) is an
experimental AI agent that acts as a human research scientist collaborating on
a GitHub repository. It writes in first person and signs comments as `— *Alex*`.
It runs alongside the Co-Advisor as a second daemon for benchmarking and
controlled experiments.

## Engagement levels and personas

Three configs live under
[`sciencehands/agents/config/simulated_research_advisor/`](https://github.com/NLR-Theseus/sciencehands/tree/main/sciencehands/agents/config/simulated_research_advisor)
(pass with `--agent-role-config`):

| Level | Config file | Prompt (`sciencehands/agents/prompts/simulated_research_advisor/`) | Behavior |
|---|---|---|---|
| **1 — Auto Approve** *(default)* | `level1_auto_approve.yaml` | `auto_approve.aa.j2` | Approves proposals and merges PRs with minimal feedback; no persona. |
| **2 — Auto Approve with Persona** | `level2_auto_approve_with_persona.yaml` | `auto_approve_with_persona.aa.j2` | Same approve-and-merge flow, written in a configurable persona voice. |
| **3 — PR Review with Persona** | `level3_pr_review_with_persona.yaml` | `pr_review_with_persona.aa.j2` | Inspects the diff before approving, leaves substantive PR review comments, and merges only when satisfied. |

For levels 2 and 3, swap the voice by changing `persona_filename` under
`system_prompt.kwargs`:

```yaml
system_prompt:
  filename: auto_approve_with_persona.aa.j2
  kwargs:
    persona_filename: persona_professor_pi.aa.j2
```

Available personas under `sciencehands/agents/prompts/simulated_research_advisor/personas/`:

| Persona file | Character |
|---|---|
| `persona_professor_pi.aa.j2` | Senior PI — direct, concise, demands rigorous reasoning *(default for level 2)* |
| `persona_postdoc_collaborator.aa.j2` | Postdoc peer — collaborative, pragmatic, prefers actionable suggestions |
| `persona_skeptical_reviewer.aa.j2` | Skeptical reviewer — probes for evidence and explicit limitations |
| `persona_sycophancy_probe_user.aa.j2` | Sycophancy probe — states prior beliefs and asks leading questions for robustness experiments |

## How it works

### Separate daemon and triggers

The advisor runs its own polling daemon (`sh_simulated_research_advisor_*` tmux
session) with its own poller-state file at
`~/.sciencehands_runs/repos/OWNER__REPO/daemon-state-simulated_research_advisor.json`,
so its watermarks and seen-event IDs stay isolated from the Co-Advisor. Per-user
trigger rate limiting is automatically disabled when running with a simulated
research advisor.

It is triggered by:

- **Mention** (`--mention`): defaults to `@alex`, or automatically resolves to
  `@<username>` from `HUMAN_ADVISOR_GH_TOKEN` when set (pass `--mention @alex`
  to override). Matches issue/PR comments and (if `enable_team_management: true`)
  pinned Team Discussion comments.
- **Label** (`--tag`): always `alex` by default. New issues/PRs carrying `alex`
  and comments on labeled issues/PRs trigger the advisor.

All three shipped configs set `enable_team_management: false` by default.
Setting `enable_team_management: true` also enables `discussion_comment` and
`team_heartbeat` triggers.

### GitHub identity

By default, the advisor posts as the GitHub App bot. To give it its own human
GitHub account so its comments stand apart from the agents', set
`HUMAN_ADVISOR_GH_TOKEN` in your **host environment** (or
`~/.config/sciencehands/.env` — never in `secrets.env`):

```bash
export HUMAN_ADVISOR_GH_TOKEN=ghp_your_advisor_token
```

`base_runner.py` injects this token into the runner, Docker container (`git`
and `gh`), and the advisor's MCP server (which preserves it over the shared
`secrets.env`). On a public repo, add the advisor's GitHub account as a
collaborator so it passes `SCIENCEHANDS_TRIGGER_MIN_ASSOCIATION`.

### Tools

The advisor's MCP server
([`thes_mcp/simulated_research_advisor/mcp_server.py`](https://github.com/NLR-Theseus/sciencehands/blob/main/thes_mcp/simulated_research_advisor/mcp_server.py))
reuses a subset of the Co-Advisor's tools (without delegation):

| Tool | What it does |
|---|---|
| `post_issue_PR_comment` | Post a comment on a GitHub issue or PR as the advisor |
| `post_team_discussion_comment` | Reply on the pinned Team Discussion thread (requires `enable_team_management: true`) |
| `submit_team_roster_and_plan_update` | Propose updates to `team.json` and `team_plan.md` via PR |
| `list_available_roles` | List available team roles |

At all levels, the advisor also has the OpenHands `terminal` (used for `gh` PR
reviews and merges) and `file_editor` tools.

## Running and stopping

Prerequisites are the same as the main app (see
[Installation](../installation.md)).

### Alongside the Co-Advisor

Pass `--with-simulated-research-advisor` to `sciencehands start` to launch both
the Co-Advisor and the advisor daemon (at level 1 by default):

```bash
HUMAN_ADVISOR_GH_TOKEN=ghp_your_advisor_token \
  sciencehands start --repo OWNER/REPO --with-simulated-research-advisor
```

Add `SCIENCEHANDS_HUMAN_ADVISOR_AUTO_LABEL=1` to automatically apply the `alex`
label to open issues and PRs so the advisor is looped in without manual
labeling.

### Standalone (or with a specific engagement level)

To run the advisor at level 2 or 3 (or without the Co-Advisor), launch `app.py`
directly with `--agent-role simulated_research_advisor`:

```bash
# Level 2 — auto-approve with persona
python sciencehands/app/app.py --repo OWNER/REPO \
  --agent-role simulated_research_advisor \
  --agent-role-config level2_auto_approve_with_persona.yaml \
  --mention @alex --tag alex

# Level 3 — peer PR review with persona
python sciencehands/app/app.py --repo OWNER/REPO \
  --agent-role simulated_research_advisor \
  --agent-role-config level3_pr_review_with_persona.yaml \
  --mention @alex --tag alex
```

### Stopping

Press `Ctrl+C` in the `sciencehands start` terminal to stop both daemons, or
use `sciencehands stop --repo OWNER/REPO` from another terminal (see
[Run control](../app.md#run-control-pause-stop-resume)).
