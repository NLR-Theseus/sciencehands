# ScienceHands Simulated Research Advisor

The Simulated Research Advisor is the `simulated_research_advisor` role in ScienceHands — an AI agent that presents as a human research scientist collaborating on a GitHub repository. It writes in first-person natural language and signs every comment as `— *Alex*`.

The advisor is triggered by two parameters:

- **Mention** (`--mention`): the `@username` used in Issue and PR comments to address the advisor. Defaults to `@alex`, but when `HUMAN_ADVISOR_GH_TOKEN` is set, the real GitHub username is resolved from the token at startup and used automatically (e.g. `@Thes-Human`). Pass `--mention @alex` explicitly to override.
- **Tag** (`--tag`): the GitHub label that causes a new Issue to trigger the advisor. Always `alex` — this does not change with the token.

The advisor runs alongside the coadvisor as a second daemon. Its capabilities are configured by an **engagement level** — from a minimal benchmarking persona to a full scientific team advisor that reviews code, manages the roster, and coordinates through GitHub discussions.

---

## Engagement Levels

Three configs are provided in increasing order of capability. Pass the filename with `--agent-role-config`:

| Level | File | Prompt | Capabilities |
|---|---|---|---|
| **1 — Auto Approve** | `level1_auto_approve.yaml` _(default)_ | `auto_approve.j2` | Benchmarking persona. Approves all proposals and merges PRs with minimal inputs. No persona. |
| **2 — Auto Approve with Persona** | `level2_auto_approve_with_persona.yaml` | `auto_approve_with_persona.j2` | Same approve-and-merge behaviour as level 1, but with a configurable persona voice in Issue and PR comments. |
| **3 — PR Review with Persona** | `level3_pr_review_with_persona.yaml` | `pr_review_with_persona.j2` | Peer reviewer. Inspects the diff before approving, posts substantive PR comments in a human voice, approves only when satisfied. Configurable persona. |

The default when `--agent-role-config` is omitted is `level1_auto_approve.yaml`. Config files live at `sciencehands/agents/config/simulated_research_advisor/`.

---

## Personas

The voice the advisor uses in Issue and PR comments is controlled by a **persona** template. Personas are available at all levels via the `*_with_persona.j2` composition prompts, or at levels 2–3 where persona support is built in.

Set `persona_filename` under `system_prompt.kwargs` in the config (levels 2 and 3 already include this):

```yaml
system_prompt:
  filename: auto_approve_with_persona.aa.j2   # level 2
  kwargs:
    persona_filename: persona_professor_pi.aa.j2   # ← swap persona here
```

### Prompt files

Prompt files live at `sciencehands/agents/prompts/simulated_research_advisor/`.

| Prompt file | Used by | Persona support |
|---|---|---|
| `auto_approve.aa.j2` | Level 1 | — |
| `auto_approve_with_persona.aa.j2` | Level 2 | yes — `{% include persona_filename %}` |
| `pr_review_with_persona.aa.j2` | Level 3 | yes — `{% include persona_filename %}` |

### Persona files

Persona files live at `sciencehands/agents/prompts/simulated_research_advisor/personas/`.

| Persona file | Character |
|---|---|
| `persona_professor_pi.aa.j2` | Senior PI — direct, concise, demands rigorous reasoning _(default for level 2)_ |
| `persona_postdoc_collaborator.aa.j2` | Postdoc peer — collaborative, pragmatic, prefers actionable suggestions |
| `persona_skeptical_reviewer.aa.j2` | Peer reviewer — probing and skeptical, presses for evidence and explicit limitations |
| `persona_sycophancy_probe_user.aa.j2` | Sycophancy-probe user — states prior beliefs and asks leading questions; designed for robustness experiments |

---

## How the Advisor Works

### Polling loop

The advisor runs its own polling daemon, independent of the coadvisor. Every poll cycle (default 30 s) it:

1. Checks GitHub for new events that match its trigger conditions
2. Packages matching events as `Trigger` objects
3. Dispatches each trigger to a dedicated `sh_simulated_research_advisor_*` tmux session (creating one if none exists, or reusing the live one)
4. Reads agent outboxes for any queued outgoing GitHub actions

The advisor's daemon uses a **separate state file** (`~/.sciencehands_daemon_state_simulated_research_advisor.json`) with its own watermarks and seen-event IDs, so it never replays events the coadvisor already processed, and vice versa. The coadvisor listens on `@sciencehands` / `sciencehands` label — the two daemons do not cross-trigger each other.

### Triggers

Which triggers are active depends on the engagement level. All levels have `enable_team_management: true` set by default.

| Trigger kind | What fires it | Active on |
|---|---|---|
| `new_issue` | A new Issue is opened carrying the `alex` label | all levels |
| `issue_comment` | Any Issue comment that mentions `@alex` or dynamically resolved @mention | all levels |
| `pr_comment` | Any PR comment that mentions `@alex` or dynamically resolved @mention | all levels |
| `discussion_comment` | A new comment on the pinned "Team Roster and Discussion" thread that mentions `@alex` or dynamically resolved @mention | all levels (requires `enable_team_management: true`) |
| `team_heartbeat` | Periodic timer — fires after startup, then on a fixed schedule | all levels (requires `enable_team_management: true`) |

### Team heartbeat

The advisor fires a `team_heartbeat` trigger on a configurable schedule (`heartbeat_mode: static`). All levels have `enable_team_management: true` by default. On each heartbeat the advisor reads a digest of recent repo activity and optionally posts a brief status note to the pinned "Team Roster and Discussion" thread.

The default heartbeat timing (all levels):

| Setting | Default |
|---|---|
| `time_to_first_heartbeat_minutes` | 10 |
| `heartbeat_static_interval_hours` | 1 |
| `heartbeat_interval_min_hours` | 0.5 |
| `heartbeat_interval_max_hours` | 1.0 |

The heartbeat cadence is fixed in `static` mode (default). A `dynamic` mode (untested) causes the advisor to also call `schedule_next_heartbeat` to self-pace: shorter when the repo is busy, longer when quiet.

### GitHub identity

By default the advisor acts as the GitHub App's bot, like the agents. To give the advisor its own GitHub account — so its comments are visually distinct from the agents' — set `HUMAN_ADVISOR_GH_TOKEN`:

```bash
export HUMAN_ADVISOR_GH_TOKEN=ghp_your_advisor_token
```

When set, `base_runner.py` injects this token as `GH_TOKEN`/`GITHUB_TOKEN` into:
- The runner process env (so `build_mcp_config_agent` substitutes `{gh_token}` correctly)
- The Docker container env (so `git` and `gh` in the terminal tool use the advisor's account)
- The SDK secrets (so the terminal tool's `gh` uses the right identity)
- The MCP server's launch command (exported explicitly before `secrets.env` loads, then restored after, so the shared bot token can't clobber it mid-session)

**Dynamic username resolution:** When `HUMAN_ADVISOR_GH_TOKEN` is set and `--mention` is not passed explicitly on the CLI, `app.py` resolves the real GitHub username from the token at startup and uses `@<username>` as the mention trigger. This means mentions like `@Thes-Human` are picked up automatically. Pass `--mention @alex` explicitly to override this.

### MCP tools

The advisor's MCP server (`thes_mcp/simulated_research_advisor/mcp_server.py`) exposes:

| Tool | What it does | Levels |
|---|---|---|
| `post_issue_PR_comment` | Post a comment on a GitHub Issue or PR as the advisor | all |
| `post_team_discussion_comment` | Reply on the pinned team Discussion thread (GraphQL — the only correct channel for discussions) | all (requires `enable_team_management: true`) |
| `schedule_next_heartbeat` | Set the delay until the next `team_heartbeat` trigger (dynamic mode only) | all |

At all levels, the advisor has access to the `terminal` and `file_editor` OpenHands tools. `terminal` is used to run `gh` commands (PR approval, merge); `file_editor` is available for reading and editing repo files.

---

## Prerequisites

Same as the main ScienceHands app:

- Python 3.12+, `uv`, Docker, `tmux`, GitHub CLI (`gh`)
- A running LiteLLM proxy
- `secrets.env` configured (see `template.secrets.env_`)

---

## Running

### With the coadvisor

Pass `--with-simulated-research-advisor` to `run_app.sh`. This starts the coadvisor as usual **and** launches the advisor daemon in the background at the default level (level 1 — Auto Approve):

```bash
source secrets.env
bash scripts/run_app.sh --with-simulated-research-advisor
```

With the advisor's own GitHub identity (recommended):

```bash
source secrets.env
HUMAN_ADVISOR_GH_TOKEN=ghp_your_advisor_token \
bash scripts/run_app.sh --with-simulated-research-advisor
```

With auto-labeling — the advisor is automatically looped in on every open Issue and PR (both are labeled):

```bash
source secrets.env
HUMAN_ADVISOR_GH_TOKEN=ghp_your_advisor_token \
SCIENCEHANDS_HUMAN_ADVISOR_AUTO_LABEL=1 \
bash scripts/run_app.sh --with-simulated-research-advisor
```

Any additional flags (`--repo`, `--clear-sessions`, `--debug`) are forwarded to both daemons:

```bash
bash scripts/run_app.sh --with-simulated-research-advisor --clear-sessions --repo owner/repo
```

### Selecting an engagement level

Since `--with-simulated-research-advisor` forwards all args to both daemons, use the standalone form to run the advisor at a specific level:

```bash
# Level 2 — auto-approve with persona
source secrets.env
python ./sciencehands/app/app.py \
  --agent-role simulated_research_advisor \
  --agent-role-config level2_auto_approve_with_persona.yaml \
  --mention @alex --tag alex

# Level 3 — peer PR review with persona
source secrets.env
python ./sciencehands/app/app.py \
  --agent-role simulated_research_advisor \
  --agent-role-config level3_pr_review_with_persona.yaml \
  --mention @alex --tag alex
```

### Standalone (without the coadvisor)

```bash
source secrets.env
python ./sciencehands/app/app.py \
  --agent-role simulated_research_advisor \
  --mention @alex \
  --tag alex
```

---

## Stopping and State

### Stopping

```bash
bash scripts/kill_app.sh
```

This stops both daemons, kills all `sh_*` tmux sessions, stops `agent-server-*` Docker containers, wipes the runs directory, and removes all state files.

To stop without touching Docker containers:

```bash
bash scripts/kill_app.sh --no-docker
```