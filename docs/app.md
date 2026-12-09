# Running the ScienceHands App

The app is the self-hosted daemon that watches
one GitHub repository, detects triggers, and routes work into long-lived
agent sessions managed by `tmux` and Docker.

This page covers starting, configuring, and operating ScienceHands as a team
lead. For developer-focused docs on the architecture, runner loops, outbox protocols, and storage layout, see
[App internals](app-internals.md).

## Starting and configuring the app

Launch the daemon for a repository:

```bash
sciencehands start --repo OWNER/REPO
```

### Settings and `sciencehands start`

Settings are declared in `sciencehands/settings.py` and read from settings files
outside the repo:

```bash
sciencehands help          # the same text as -h; `help <command>` explains one command
sciencehands init          # asks for credentials + LLM endpoint, writes the user file, checks it
sciencehands doctor --repo OWNER/REPO  # checks settings, GitHub, Team Renderer App id, image, LLM, MCP servers
sciencehands config show   # every setting, its value (secrets masked), and where it came from
sciencehands config set KEY VALUE  # save one setting to your settings file; `config unset KEY` removes it
sciencehands start --repo OWNER/REPO [--enable-otel] [daemon flags…]
```

Where a configuration value comes from, highest precedence first:

| | Source | |
|---|---|---|
| 1 | Your shell | Anything already exported. |
| 2 | `--env-file PATH` | Accepted before or after any subcommand. Created by specifying `--output-file PATH` with `sciencehands init`. |
| 3 | `~/.config/sciencehands/.env` | Honors `$XDG_CONFIG_HOME`. Written by `sciencehands init`. |
| 4 | `secrets.env` at the repo root | **Agent-safe settings only** (`GH_TOKEN`, `LLM_*`, …). Written by `sciencehands init`. |
| 5 | Defaults in `settings.py` | Built-in defaults. |

`sciencehands init` asks once and writes both:

- **Host settings (default: `~/.config/sciencehands/.env`, set custom path with `--output-file PATH`):** read by the daemon (GitHub App
  settings, optional agent-server image override, host-only tokens).
- **Agent secrets (`secrets.env` at the repo root):** bind-mounted into every agent
  container (global `LLM_MODEL`, `LLM_API_KEY`, `LLM_BASE_URL`, plus optional `TAVILY_API_KEY`
  or `SFAPI_KEY_PATH` / Slurm defaults — see [HPC setup](tools.md#setup-and-auth)).
  `init` removes any stale `GH_TOKEN`/`GITHUB_TOKEN` from `secrets.env` so agents
  always use the App's rotating installation token.
- Files are `KEY=value` lines; `export KEY=value` works too. Paths expand `~` and `$VAR`.
- **An empty value means unset** at every layer, so a copied template full of `KEY=` lines does not blank out defaults.
- **Host-only secrets** (`SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH`,
  `SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN`, `HUMAN_ADVISOR_GH_TOKEN`) are *not applied*
  from `secrets.env`, which is bind-mounted into every agent container; `start` and
  `config show` warn when they find one there.
- Every other `sciencehands` command (`status`, `pause`, `stop`, `resume`, `reset-repo`)
  reads the same settings files.

**Which model.** Each agent (and its condenser) can use a unique LLM. This is usually set in the agent's YAML configuration file. If using the global `LLM_MODEL`, it applies to all agents that do not have an explicit `model_name` set. The global `LLM_MODEL` has no hardcoded fallback:

- Unset, it becomes the **first `model_name` in your LiteLLM proxy config**, and
  `config show` names that file as the source. `start` prints the model it resolved.
- Set to `litellm_proxy/<name>` the config does not serve, `start` refuses and lists
  the names it does serve before any agent starts.
- Set to a direct provider model (`anthropic/…`), it is left alone.
- `SCIENCEHANDS_LITELLM_CONFIG` points at a proxy config outside this checkout.



### Agent-server image

Sessions run in a pre-built Docker image whose default version is set in
`sciencehands/settings.py`. 

??? note "Custom agent-server image"

    To use a custom image, set:

    ```bash
    export SCIENCEHANDS_AGENT_SERVER_IMAGE='ghcr.io/nlr-theseus/agent-server-source-theseus:<VERSION>'
    ```

    If the published image does not run on your platform, build it locally from the
    repository root and point `SCIENCEHANDS_AGENT_SERVER_IMAGE` at the result:

    ```bash
    bash docker/build.sh
    ```

    See [docker/README.md](https://github.com/NLR-Theseus/sciencehands/blob/main/docker/README.md).
    Docker images are always generic; to select a contributed team overlay at
    runtime, set the `SCIENCEHANDS_TEAM` env variable (see [Changing the selected team](agent-team-harness.md#changing-the-selected-team)).

## Day-to-day operations

### Run control (pause / stop / resume)

`sciencehands start` occupies its own terminal. To hold or release a running
daemon, use `sciencehands` from a **second** terminal:

```bash
sciencehands pause  --repo OWNER/REPO   # soft hold
sciencehands stop   --repo OWNER/REPO   # hard hold
sciencehands resume --repo OWNER/REPO
sciencehands status --repo OWNER/REPO

sciencehands stop   --repo OWNER/REPO --issue 42   # just Issue #42's cosolver
sciencehands resume --repo OWNER/REPO --issue 42

# After releasing repository/issue holds, explicitly restart one stopped SWE session:
sciencehands resume --repo OWNER/REPO --session-id sh_swe_OWNER__REPO__TIMESTAMP
```

| Flag | Meaning | Accepted by |
|---|---|---|
| `--repo OWNER/REPO` | Which repo to control. Defaults to the last repo started or successfully controlled; **required** for `reset-repo` | all |
| `--issue N` | Hold or release just that Issue's cosolver, leaving the rest of the repo working | `pause`, `stop`, `resume` |
| `--session-id ID` | Authorize one stopped SWE session to restart, subject to `max_swe_agents`. Does not release repository/issue holds; cannot be combined with `--issue` | `resume` |
| `--note "why"` | Reason for the hold, echoed back by `status` | `pause`, `stop` |

| | `pause` (soft) | `stop` (hard) |
|---|---|---|
| Effect on the agent | Finishes the step it is on, then waits | Killed now |
| Container / tmux | Stay up | Reaped |
| Resume cost | Instant — conversation still in memory | Full restart: container boot, fresh clone, MCP dep install |
| Mid-tool-call work | Completes | Lost (the step is not replayed) |
| Agent's checkout | Untouched | Discarded with the container; re-cloned on the default branch |

- **While held**, the daemon keeps polling GitHub so nothing is missed; incoming
  triggers wait in session inboxes or a pending spool until `resume`.
- **A hard stop keeps the conversation history** (reloaded on `resume`), but
  discards unpushed local changes in a container's git checkout.
- **`resume` does not pick up changed agent settings** (model, prompt, tools, or
  team overlay). Use [Resetting one session's conversation](#resetting-one-sessions-conversation)
  after changing those.
- **`resume` does not auto-restart a crashed session** that lacks a verified
  operator stop; follow the `stop` → wait → `resume` steps printed by the CLI.

For control-file, lock, and spool details, see [Control plane mechanics](app-internals.md#control-plane-mechanics).

### Resetting one session's conversation

A resumed session restores the agent it was **created** with, so changing the
model, a prompt, the tool list, an MCP server, or the team overlay has no effect
on an existing session. The runner fingerprints the agent spec at startup and
refuses to start if it has changed.

To start a fresh conversation with the new settings:

```bash
sciencehands stop --repo OWNER/REPO                 # refuses while running
sciencehands reset-conversation --repo OWNER/REPO
sciencehands resume --repo OWNER/REPO
```

| Flag | Meaning |
|---|---|
| `--repo OWNER/REPO` | Which repo's session to act on |
| `--issue N` | Target a session associated with this issue; multiple matches require a more specific selector |
| `--coadvisor` | Target the coadvisor (required when cosolver sessions also exist) |
| `--session-id ID` | Target one exact session, including an SWE agent (find IDs with `sciencehands status`) |
| `--yes` | Skip the confirmation prompt |

**Nothing is deleted.** Reset bumps a conversation epoch so the server creates a
new conversation while leaving the retired conversation on disk under
`<workspace>/agent_conversations/`. 
Agents can and will read from retired conversations to reconstruct context.

### Resetting a repo

```bash
sciencehands reset-repo --repo OWNER/REPO
```

Wipes the repo back to a blank slate with an open ScienceHands team-scaffolding
PR — the state a fresh run expects. It prints a preview of everything it will
destroy (default branch history, other branches, issues, PRs, discussions,
workflow runs, live sessions, and containers) and asks `y/N` before making any
changes.

**Starting from another repo's content:**

```bash
sciencehands reset-repo --repo OWNER/REPO --copy-from SRC_OWNER/SRC_REPO
sciencehands reset-repo --repo OWNER/REPO --copy-from SRC_OWNER/SRC_REPO --copy-ref 418d5847
```

`--copy-from` seeds the single orphan commit on the default branch with a
snapshot of `SRC_OWNER/SRC_REPO`'s files (without its git history). Add
`--copy-ref` for a specific commit SHA, tag, or branch. The source repo is only
read, never modified.

| Flag | Meaning |
|---|---|
| `--repo OWNER/REPO` | **Required** (never inferred for an irreversible wipe) |
| `--copy-from SRC` | Seed the wiped default branch from another repo (`OWNER/REPO` or URL) |
| `--copy-ref REF` | Commit, tag, or branch to snapshot from `--copy-from` |
| `--yes` | Skip the confirmation prompt (required in non-TTY / scripted runs) |
| `--no-scaffold` | Leave the repo blank without opening a team-setup PR |

Notes:

- Live agents and containers for the repo are stopped automatically before
  GitHub is touched, and the repo is held at `stopped` until the reset finishes.
  If a reset fails partway, resolve the reported error and retry `reset-repo`.
- **PRs cannot be deleted** on GitHub, only closed.
- **Issue deletion requires repo admin**; without it, issues are closed instead
  (the preview tells you up front).
- Workflow-run cancellation/deletion uses `SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN`
  or your `gh` login.

See [Crash recovery and reset teardown](app-internals.md#crash-recovery-and-reset-teardown)
for container attribution and teardown mechanics.

### Recovering an unhealthy Co-Advisor

When an explicit user mention of the Co-Advisor ends in an SDK error, stuck
state, runner exception, or a terminal run with no observed progress, the daemon
posts a **recovery needed** notice on the triggering issue, PR, or Discussion
thread. The notice does **not** automatically retry or reset the conversation.

To recover:

1. Inspect execution health in the viewer (`sciencehands viewer`) or runner logs,
   and fix any underlying LLM service or credential issue.
2. Stop the repository with `sciencehands stop --repo OWNER/REPO` and keep the
   daemon running until it confirms the sessions have stopped.
3. Retire the unhealthy Co-Advisor conversation with
   `sciencehands reset-conversation --repo OWNER/REPO --coadvisor` (this retains
   the old conversation history on disk).
4. Run `sciencehands resume --repo OWNER/REPO`, confirm the fresh conversation
   makes progress, and ask the user to resubmit their request.

## Cost tracking

Cost tracking for the agent team is best-effort observability and does not stop or throttle agent
execution:

- **Terminal summary:** the running daemon prints a cross-session token and
  estimated USD cost table roughly every 60 seconds (covering prompt, completion,
  cache, reasoning, and Open Deep Research tool usage).
- **Pinned discussion summary:** when team management is enabled, each
  Co-Advisor heartbeat edits a daemon-generated cost-tracker comment on the
  pinned **Team Roster and Discussion** thread, aggregating cumulative spend
  across restarts by agent identity bucket.
- **Estimates, not billing receipts:** USD figures are estimated from LiteLLM's
  pricing catalog; provider discounts, context tiers, proxy markups, and
  external search API fees (such as Tavily) are not included.

See [Token usage and cost tracking](app-internals.md#token-usage-and-cost-tracking) for more details.

## Who can trigger ScienceHands?

ScienceHands acts only on posts from people whose relationship to the repo is at
least `SCIENCEHANDS_TRIGGER_MIN_ASSOCIATION`:

| Value | Who |
|---|---|
| `OWNER` | The repository owner. |
| `MEMBER` | Members of the organization that owns the repo. |
| `COLLABORATOR` | People given access to the repo. |
| `CONTRIBUTOR` (default) | People with a merged commit or PR in the repo. |
| `NONE` | Anyone. |

On a public repo the minimum is always at least `COLLABORATOR`. To change it:

```bash
sciencehands config set SCIENCEHANDS_TRIGGER_MIN_ASSOCIATION COLLABORATOR
```

Anyone below the minimum receives a rate-limited automated reply explaining who
can trigger the bot. If you run a simulated research advisor on a public repo,
add its account as a collaborator.

**Rate limit per user:**

The daemon accepts at most `SCIENCEHANDS_TRIGGER_RATE_LIMIT` triggers (default
`5`) from one GitHub user in any 60-second window. Triggers over the limit are
dropped (not queued) with an automated notice asking the user to wait. Set to
`0` to disable; it is disabled automatically when running with a simulated
research advisor.

## How does ScienceHands get triggered?

Trigger sources:

1. **Mention match** (default `@sciencehands`, case-insensitive; override with `SCIENCEHANDS_MENTION`) — matches mentions in issue bodies, issue/PR comments, inline PR review comments, and comments or replies on the pinned "Team Roster and Discussion" thread (coadvisor only).
2. **Label match** (default `sciencehands`, case-insensitive exact or substring match; override with `SCIENCEHANDS_TAG` / `--tag`) — triggers when a new issue or PR is opened with a matching label, and causes every subsequent comment or inline PR review comment on a labeled issue/PR (from anyone other than the bot) to trigger without needing `@sciencehands`. Transcript issues (`sciencehands-transcript`) are always ignored.
3. **`team_heartbeat`** — a periodic daemon-originated check-in so the coadvisor can reconcile the roster, discussion, and live cosolvers in one batch.

The daemon's poller strips generated token-usage footers before mention matching so cost
metadata cannot retrigger the daemon.

## How do I see what agent team members are doing?

ScienceHands offers two primary ways to monitor your agent team directly on GitHub (in addition to the [Local agent team viewer](overview.md#local-agent-team-viewer)):

**ScienceHands GitHub Transcripts**: Each active agent session maintains one GitHub issue labeled `sciencehands-transcript` whose body is edited in place (so checking progress produces no notification spam). The issue shows the session's **Runner status** and **Conversation execution** health, followed by two collapsible sections: agent-to-agent messages (delegations and status updates) and a rolling window of the agent's recent steps. Transcript issues are read-only for humans and are ignored by the daemon so agents never trigger on them.

**Team roster and plan**: When team management is enabled, the Co-Advisor maintains the team's roster (`team.json` / `TEAM.md`) and research plan (`team_plan.md`) in the repository and mirrors the current roster, assignments, active branches, and cumulative cost tracker onto the pinned **Team Roster and Discussion** thread. Humans can inspect the team's state at a glance there, tag `@sciencehands` in the discussion to coordinate with the Co-Advisor, or review pull requests proposing updates to the roster and plan.

## Reference

### Required environment variables

The complete list with defaults lives in `sciencehands/settings.py`;
`sciencehands config show` prints every setting and its source. The ones most
often configured:

| Variable | Meaning |
|---|---|
| `SCIENCEHANDS_GITHUB_HOST` | GitHub host (`github.com` by default; set a GitHub Enterprise Server host or `<tenant>.ghe.com`). |
| `SCIENCEHANDS_TEAM_RUNS_ON` | `runs-on` label for the team-render workflow (`ubuntu-latest` by default; set your self-hosted runner label on Enterprise Server). |
| `SCIENCEHANDS_GH_APP_*`, `SCIENCEHANDS_APP_SLUG`, `SCIENCEHANDS_AUTH_DIR` | GitHub App Client ID, private key path, slug, and rotating-token directory. Host env only, never `secrets.env`. |
| `SCIENCEHANDS_TEAM_RENDER_APP_ID` | App ID of the Team Renderer App (required when team management is enabled). |
| `SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN` | Optional admin-scoped token used only for ruleset-bypass setup and `reset-repo` admin actions. Host env only, never `secrets.env`. |
| `SCIENCEHANDS_TEAM` | Contributed team variation ID to materialize at startup (e.g. `SH_DEFAULT_TEAM_1`, `SH_CFD_TEAM_0`). |
| `LLM_MODEL`, `LLM_API_KEY`, `LLM_BASE_URL` | LLM model alias (defaults to the first model in `litellm/config.yaml`), proxy API key, and container-reachable proxy URL. |
| `SCIENCEHANDS_AGENT_SERVER_IMAGE` | Override the pre-built agent-server Docker image. |
| `SCIENCEHANDS_AGENT_SERVER_PORT` | Base port for runner workspace servers (integer 1–64487). |
| `SCIENCEHANDS_RUN_ROOT` | Root directory for session workspaces, registry, and poller state (default `~/.sciencehands_runs`). |
| `SCIENCEHANDS_TRIGGER_MIN_ASSOCIATION` | Minimum author association allowed to trigger agents (`OWNER`, `MEMBER`, `COLLABORATOR`, `CONTRIBUTOR`, `NONE`). |
| `SCIENCEHANDS_TRIGGER_RATE_LIMIT` | Max triggers per GitHub user per 60 seconds (default `5`; `0` disables). |
| `SCIENCEHANDS_RUNTIME_STATUS` | Enable/disable transient `<runtime_status>` headroom notices (default `true`; see [Runtime budget awareness](app-internals.md#runtime-budget-awareness)). |
| `SCIENCEHANDS_RUN_TIMEOUT_SECONDS` | Host wait timeout per agent run in seconds, or `inf` (default `9000`). |

### Important CLI options

Flags passed after `sciencehands start --repo OWNER/REPO` (or directly to `app.py`):

| Flag | Meaning | Default |
|---|---|---|
| `--repo OWNER/REPO` | Repo to monitor (auto-inferred from git remote if omitted) | |
| `--agent-role` | Top-level role for poller routing | `coadvisor` |
| `--agent-role-config` | Role config YAML filename under the selected role | `default.yaml` |
| `--execution-environment` | Profile name from the selected role YAML | `default` |
| `--interval` | Polling interval in seconds | `10` |
| `--mention` | Mention token trigger | `@sciencehands` |
| `--clear-sessions` | Stop sessions (containers first) and clear this repo's registry, run artifacts, and poller state | |
| `--dry-run` | Poll and route without launching or acting | |
| `--with-simulated-research-advisor` | Run a simulated human advisor beside the daemon | |
