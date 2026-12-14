# Simulated Research Advisor

The Simulated Research Advisor (`simulated_research_advisor` role) is an
experimental AI agent that acts as a human research scientist collaborating on
a GitHub repository. The prompts ask the advisor to write in the first person
and sign as Alex. Posted issue and PR comments can also include the issue
number and a token-usage footer.
It runs alongside the Co-Advisor as a second daemon for benchmarking and
controlled experiments.

## Engagement levels and personas

Three configs live under
[`sciencehands/agents/config/simulated_research_advisor/`](https://github.com/NLR-Theseus/sciencehands/tree/main/sciencehands/agents/config/simulated_research_advisor)
(pass with `--agent-role-config`):

| Level | Config file | Prompt (`sciencehands/agents/prompts/simulated_research_advisor/`) | Behavior |
|---|---|---|---|
| **1 — Auto Approve** *(default)* | `level1_auto_approve.yaml` | `auto_approve.aa.j2` | Instructed to auto-approve the initial team setup PR and check mergeability before approving and merging other PRs. No persona. |
| **2 — Auto Approve with Persona** | `level2_auto_approve_with_persona.yaml` | `auto_approve_with_persona.aa.j2` | Uses a configurable persona and checks mergeability before approving and merging, with no special case for the initial setup PR. |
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

The advisor has its own polling process. The `sh_simulated_research_advisor_*`
tmux session runs the agent, not the poller. The poller keeps its own state at
`~/.sciencehands_runs/repos/OWNER__REPO/daemon-state-simulated_research_advisor.json`,
so its watermarks and seen-event IDs stay isolated from the Co-Advisor. The
advisor disables its own trigger rate limit. The paired launcher also disables
the Co-Advisor's rate limit; starting an advisor separately does not change an
already-running Co-Advisor.

It is triggered by:

- **Mention** (`--mention`): defaults to `@alex`, or automatically resolves to
  `@<username>` from `HUMAN_ADVISOR_GH_TOKEN` when set (pass `--mention @alex`
  to override). Matches the body of a new issue, issue/PR comments, and
  comments in the Team Discussion.
- **Label or Git tag** (`--tag`): The paired launcher sets `--tag alex`.
  When starting the advisor directly, pass `--tag alex` to match that behavior;
  otherwise it uses `SCIENCEHANDS_TAG` or `sciencehands`. New issues or PRs with
  a matching label, and comments on those issues or PRs, can trigger the advisor.
  A matching new Git tag can trigger it without an issue or PR.

All three shipped configs set `enable_team_management: false`. The advisor can
still respond to mentions in an existing Team Discussion. The daemon finds it
by title, not pin status. Enabling team management also enables heartbeats.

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
| `post_team_discussion_comment` | Post or reply on the Team Discussion; requires access to the Discussion, not team management. |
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

To run level 3 alongside the Co-Advisor, add
`--advisor-role-config level3_pr_review_with_persona.yaml` to the same command.

Add `SCIENCEHANDS_HUMAN_ADVISOR_AUTO_LABEL=1` to automatically apply the `alex`
label to open issues and PRs so the advisor is looped in without manual
labeling.

### Standalone

To run the advisor without the Co-Advisor, use `sciencehands start`
with `--agent-role simulated_research_advisor` so saved settings are loaded:

```bash
# Level 2 — auto-approve with persona
sciencehands start --repo OWNER/REPO \
  --agent-role simulated_research_advisor \
  --agent-role-config level2_auto_approve_with_persona.yaml \
  --mention @alex --tag alex

# Level 3 — peer PR review with persona
sciencehands start --repo OWNER/REPO \
  --agent-role simulated_research_advisor \
  --agent-role-config level3_pr_review_with_persona.yaml \
  --mention @alex --tag alex
```

### Stopping

To shut down both polling daemons, press `Ctrl+C` in the terminal running the
paired `sciencehands start` command. `sciencehands stop --repo OWNER/REPO`
requests a [hard hold on agent sessions](../app.md#run-control-pause-stop-resume);
it does not shut down either poller.
