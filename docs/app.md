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

ScienceHands reads host settings and agent secrets from separate files. It looks
for `secrets.env` in `$SCIENCEHANDS_HOME` if set; otherwise it uses the
ScienceHands checkout root, or the current working directory for an installation
without a checkout.

```bash
sciencehands help          # the same text as -h; `help <command>` explains one command
sciencehands init          # asks for credentials + LLM endpoint, writes the user file, checks it
sciencehands doctor --repo OWNER/REPO  # checks settings, GitHub, Team Renderer App id, image, LLM, MCP servers
sciencehands config show   # settings, their sources, and masked secret values
sciencehands config set KEY VALUE  # save one setting to your settings file; `config unset KEY` removes it
sciencehands start --repo OWNER/REPO [daemon flags…]
```

Where a configuration value comes from, highest precedence first:

| | Source | |
|---|---|---|
| 1 | Your shell | Anything already exported. |
| 2 | `--env-file PATH` | Accepted before any subcommand. Created by specifying `--output-file PATH` with `sciencehands init`. |
| 3 | `~/.config/sciencehands/.env` | Honors `$XDG_CONFIG_HOME`. Written by `sciencehands init`. |
| 4 | `secrets.env` | **Agent-safe settings only** (`GH_TOKEN`, `LLM_*`, …). Written by `sciencehands init`. |
| 5 | Defaults in `settings.py` | Built-in defaults. |

??? note "What if I use a setting's alias?"

    The table applies when the same setting name appears in more than one place.
    ScienceHands checks the full name before its aliases. For example,
    `SCIENCEHANDS_GITHUB_HOST` in a settings file takes precedence over `GH_HOST`
    in your shell.

`sciencehands init` asks once and writes both:

- **Host settings (default: `~/.config/sciencehands/.env`, set custom path with `--output-file PATH`):** read by the daemon (GitHub App
  settings, optional agent-server image override, host-only tokens).
- **Agent secrets (`secrets.env`):** bind-mounted into every agent
  container (global `LLM_MODEL`, `LLM_API_KEY`, `LLM_BASE_URL`, plus optional `TAVILY_API_KEY`
  or `SFAPI_KEY_PATH` / Slurm defaults — see [HPC setup](tools.md#setup-and-auth)).
  `init` removes stale `GH_TOKEN`/`GITHUB_TOKEN` entries from `secrets.env`.
  With managed App credentials, the daemon refreshes the installation token
  in a file. The container's `gh` wrapper and Git credential helper read that
  file when needed; a process that keeps its initial token can outlive it.

??? note "File format"

    - Files are `KEY=value` lines; `export KEY=value` works too. Paths expand `~` and `$VAR`.
    - **An empty value means unset** at every layer, so a copied template full of `KEY=` lines does not blank out defaults.
    - **Host-only secrets** Keep `SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH`,
      `SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN`, `HUMAN_ADVISOR_GH_TOKEN`) out of `secrets.env`, which is bind-mounted into every agent container; `start` and
      `config show` warn when they find one there.
    - Every other `sciencehands` command (`status`, `pause`, `stop`, `resume`, `reset-repo`)
      reads the same settings files.

## Setting the LLM Models

Each agent (and its condenser) on the team can use a different LLM . This is usually set in the agent's YAML configuration file (`model` and `condenser_model`, using the LiteLLM proxy catalog names). If instead you want to use the global `LLM_MODEL`, make sure `model` and `condenser_model` stay commented out in each agent's YAML file. 

The global `LLM_MODEL` has no hardcoded fallback:

- Unset, it becomes the **first `model_name` in your LiteLLM proxy config**, and
  `config show` names that file as the source. `start` prints the model it resolved.
- Set to `litellm_proxy/<name>` that the config does not serve, `start` refuses and lists
  the names it does serve before any agent starts.
- Set to a direct provider model (`anthropic/…`), it is left alone.
- By default, ScienceHands reads `litellm/config.yaml` from the ScienceHands home directory.
  If your LiteLLM proxy uses a different config file, set `SCIENCEHANDS_LITELLM_CONFIG` to that file’s path.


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
    runtime, set the `SCIENCEHANDS_TEAM` env variable (see [Changing the selected team](configuration.md#changing-the-selected-team)).

## Day-to-day operations

### Run control (pause / stop / resume)

`sciencehands start` occupies its own terminal. Use a **second** terminal to
hold or release agent sessions. `stop` records a request; the daemon keeps
running and stops the affected sessions on its next control check.

```bash
sciencehands pause  --repo OWNER/REPO   # soft hold
sciencehands stop   --repo OWNER/REPO   # hard hold
sciencehands resume --repo OWNER/REPO
sciencehands status --repo OWNER/REPO

sciencehands stop   --repo OWNER/REPO --issue 42   # includes SWE sessions tied to Issue #42
sciencehands resume --repo OWNER/REPO --issue 42

# Releasing the hold does not restart a stopped SWE session. Authorize it separately:
sciencehands resume --repo OWNER/REPO --session-id sh_swe_OWNER__REPO__TIMESTAMP
```

| Flag | Meaning | Accepted by |
|---|---|---|
| `--repo OWNER/REPO` | Which repo to control. Defaults to the last repo started or successfully controlled; **required** for `reset-repo` | all |
| `--issue N` | Hold or release sessions tied to this issue, including its Co-solver and any associated SWE sessions | `pause`, `stop`, `resume` |
| `--session-id ID` | Authorize one stopped SWE session to restart, subject to `max_swe_agents`. Does not release repository/issue holds; cannot be combined with `--issue` | `resume` |
| `--note "why"` | Reason for the hold, echoed back by `status` | `pause`, `stop` |

| | `pause` (soft) | `stop` (hard) |
|---|---|---|
| Effect on the agent | Finishes the step it is on, then waits | Terminated when the daemon applies the stop request |
| Container / tmux | Stay up | Reaped |
| Resume cost | Instant — conversation still in memory | Full restart: container boot, fresh clone, MCP dep install |
| Mid-tool-call work | Completes | Lost (the step is not replayed) |
| Agent's checkout | Untouched | Discarded with the container; re-cloned on the default branch |

- **While held**, the daemon keeps polling GitHub; incoming
  triggers wait in session inboxes or a pending spool until `resume`.
- **A hard stop keeps the conversation history** (reloaded on `resume`), but
  discards unpushed local changes in a container's git checkout.
- **`resume` does not pick up changed agent settings** (model, prompt, tools, or
  team overlay). Use [Resetting one session's conversation](#resetting-one-sessions-conversation)
  after changing those.
- **`resume` does not auto-restart a crashed session** that lacks a verified
  operator stop; follow the `stop` → wait → `resume` steps printed by the CLI.

For control-file, lock, and spool details, see [Control plane mechanics](app-internals.md#control-plane-mechanics).

After `sciencehands stop --repo`, press `Ctrl+C` in the `sciencehands start` terminal to stop the polling daemon. 

### Resetting one session's conversation

A resumed session restores the agent it was **created** with, so changing the
model, a prompt, the tool list, an MCP server, or the team overlay has no effect
on an existing session. The runner fingerprints the agent spec at startup and
refuses to start if it has changed.

For example, to start a fresh Co-Advisor conversation with the new settings:

```bash
sciencehands stop --repo OWNER/REPO
# Wait for "control: stopped <session_id>" for the Co-Advisor in the daemon terminal.
sciencehands reset-conversation --repo OWNER/REPO --coadvisor
sciencehands resume --repo OWNER/REPO
```

`reset-conversation` refuses to proceed if the target container is still
running or its state cannot be verified. The `stop` command returning is not
confirmation that the container has stopped.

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
Agents can and will read from retired conversations using terminal tools to reconstruct context, but note that previous history is not loaded into the new conversation.

### Resetting a repo

```bash
sciencehands reset-repo --repo OWNER/REPO
```

The command previews the reset and asks for confirmation. What happens next
depends on whether it can confirm that the default branch allows force-pushes:

- **Not confirmed:** It opens a draft **reset PR** for a human to review and
  merge, then returns. It does not stop agents, delete repository content, or
  install team scaffolding. This also applies when you use `--copy-from`.
- **Confirmed:** It holds the repo, stops its agents, and performs the
  destructive cleanup, including replacing the default branch history. By
  default it then installs team scaffolding; the **team-setup PR** is separate
  from the draft reset PR above.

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
| `--no-scaffold` | Skip team scaffolding after a destructive reset |

Notes:

- A successful destructive reset removes the reset hold; the latest operator
  request still applies (for example, a pause requested during the reset).
  If the reset fails, the repo stays held and completed changes are **not**
  rolled back. Check the step logs, resolve the error, and retry `reset-repo`;
  `resume` does not clear a failed reset hold.
- **PRs cannot be deleted** on GitHub, only closed.
- Reset deletes issues when GitHub permits it and otherwise closes them. If
  the preview cannot determine permission, it lists both possibilities.
- To cancel or delete workflow runs, reset tries available credentials: the
  provisioning token, your `gh` login, then the App token. A credential must
  have Actions write access to change runs.

See [Crash recovery and reset teardown](app-internals.md#crash-recovery-and-reset-teardown)
for container attribution and teardown mechanics.

### Recovering an unhealthy Co-Advisor

If the Co-Advisor errors, gets stuck, or finishes without observable progress
after a direct mention, the daemon can post a **recovery needed** notice on the
triggering thread. It skips the notice if the bot has already replied or posted
a notice for that request. The notice does not retry the request or reset the
conversation.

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

    ![The daemon's terminal cost table: one row per session, with indented rows for the agent and its condenser, and a total](assets/screenshots/cost-table-terminal.png)

- **Comment footer:** agent comments on GitHub end with the conversation's
  token usage so far: prompt, completion and cache-read tokens, and estimated
  cost.

    ![A Co-Advisor comment on GitHub ending with its token-usage footer](assets/screenshots/cost-footer-on-comment.png)

- **Pinned discussion summary:** when team management is enabled, each
  Co-Advisor heartbeat edits a daemon-generated cost-tracker comment on the
  pinned **Team Roster and Discussion** thread, aggregating cumulative spend
  across restarts by agent identity bucket.

    ![The cost-tracker comment in the pinned Discussion thread](assets/screenshots/cost-comment.png)

**Estimates, not billing receipts:** USD figures are estimated from LiteLLM's
  pricing catalog; provider discounts, context tiers, proxy markups. External API fees (such as Tavily) are not included.

See [Token usage and cost tracking](app-internals.md#token-usage-and-cost-tracking) for more details.

## Who can trigger ScienceHands?

ScienceHands acts only on posts from the people that
`SCIENCEHANDS_TRIGGER_MIN_ASSOCIATION` allows:

| Value | Who |
|---|---|
| `OWNER` | The repository owner. |
| `MEMBER` | Members of the organization that owns the repo who have write access to it. |
| `COLLABORATOR` | People with write access to the repo. |
| `CONTRIBUTOR` (default) | People with write access, or with a merged commit or PR in the repo. |
| `NONE` | Anyone. |

Write access counts however it was granted: as a collaborator, through a team,
or through the organization's base permission. An organization member with write
access doesn't need to be added as a collaborator. People with read access only
can't trigger agents, unless they have a merged commit or PR and the minimum is
`CONTRIBUTOR`.

With `MEMBER`, members whose organization membership is private can't trigger
agents, because ScienceHands can't confirm their membership. Use `COLLABORATOR`
to let them in by their write access.

On a public repo the minimum is always at least `COLLABORATOR`. To change it:

```bash
sciencehands config set SCIENCEHANDS_TRIGGER_MIN_ASSOCIATION COLLABORATOR
```

When someone below the minimum explicitly mentions the bot, the daemon can
reply explaining who may trigger it. It sends at most one such notice per
login per hour; it does not reply to a denied label-only trigger.
If you run a simulated research advisor on a public repo,
add its account as a collaborator.

**Rate limit per user:**

The daemon accepts at most `SCIENCEHANDS_TRIGGER_RATE_LIMIT` triggers (default
`5`) from one GitHub user in any 60-second window. Triggers over the limit are
dropped, not queued. The daemon sends at most one wait notice per user per
rate-limit window. Set to
`0` to disable; it is disabled automatically when running with a simulated
research advisor.

## How does ScienceHands get triggered?

Trigger sources:

1. **Mention match** (case-insensitive; use `--mention` to override) — matches mentions in issue bodies, issue/PR comments, inline PR review comments, and comments or replies on the pinned "Team Roster and Discussion" thread (coadvisor only).
2. **Label match** (default `sciencehands`, case-insensitive exact or substring match; override with `SCIENCEHANDS_TAG` / `--tag`) — triggers when a new issue or PR is opened with a matching label, and causes every subsequent comment or inline PR review comment on a labeled issue/PR (from anyone other than the bot) to trigger without needing `@sciencehands`. Transcript issues (`sciencehands-transcript`) are always ignored.
3. **`team_heartbeat`** — a periodic daemon-originated check-in so the coadvisor can reconcile the roster, discussion, and live cosolvers in one batch.

Without `--mention`, the daemon checks the role's `mention` setting, then `SCIENCEHANDS_MENTION`, then `@sciencehands`. A simulated advisor with its own GitHub token uses its resolved `@login` instead, unless `--mention` was given.

Token-usage footers are stripped before a prompt is built from a trigger so that metadata does not appear in agent prompts.

## How do I see what agent team members are doing?

ScienceHands offers two primary ways to monitor your agent team directly on GitHub (in addition to the [Local agent team viewer](overview.md#local-agent-team-viewer)):

**ScienceHands GitHub Transcripts**: When transcripts are enabled, the daemon publishes session activity to a GitHub issue labeled `sciencehands-transcript` and updates its body in place. A newly started session may not have a transcript yet. The issue shows the session's **Runner status** and **Conversation execution** health, followed by two collapsible sections: agent-to-agent messages (delegations and status updates) and a rolling window of the agent's recent steps. Treat transcripts as an activity log, not a place to send instructions: the daemon ignores them as input.

![The repository's Issues tab filtered on "transcript", listing one transcript issue each for the Co-Advisor and a cosolver session](assets/screenshots/transcript-issues.png)

Hide transcripts by filtering them out: in the Issues tab search bar, use `-label:sciencehands-transcript`.

**Team roster and plan**: The Co-Advisor proposes roster and plan changes in pull requests. The team-render workflow publishes the roster, assignments, branches, and plan to the Team Discussion; the daemon updates a separate cost-tracker comment on a heartbeat. Humans can inspect the team's state at a glance there, tag `@sciencehands` in the discussion to coordinate with the Co-Advisor, or review pull requests proposing updates to the roster and plan.

## Reference

### Required environment variables

The complete list with defaults lives in `sciencehands/settings.py`;
`sciencehands config show` lists registered settings and any extra keys found in
settings files. The ones most
often configured:

| Variable | Meaning |
|---|---|
| `SCIENCEHANDS_GITHUB_HOST` | GitHub host (`github.com` by default; set a GitHub Enterprise Server host or `<tenant>.ghe.com`). |
| `SCIENCEHANDS_TEAM_RUNS_ON` | `runs-on` label for the team-render workflow (`ubuntu-latest` by default; set your self-hosted runner label on Enterprise Server). |
| `SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH` | Host-only path to the App's private key. Keep it out of `secrets.env`. |
| `SCIENCEHANDS_GH_APP_CLIENT_ID`, `SCIENCEHANDS_GH_APP_INSTALLATION_ID`, `SCIENCEHANDS_APP_SLUG`, `SCIENCEHANDS_AUTH_DIR` | App identifiers and the directory where the daemon publishes tokens. These normally go in host settings, but are not classified as host-only. |
| `SCIENCEHANDS_TEAM_RENDER_APP_ID` | App ID of the Team Renderer App (required when team management is enabled). |
| `SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN` | Optional admin-scoped token used for ruleset-bypass setup and repo reset; reset can also use it to read a `--copy-from` source. Host env only, never `secrets.env`. |
| `SCIENCEHANDS_TEAM` | Contributed team variation ID to materialize at startup (e.g. `SH_DEFAULT_TEAM_1`, `SH_CFD_TEAM_0`). |
| `LLM_MODEL`, `LLM_API_KEY`, `LLM_BASE_URL` | LLM model alias (defaults to the first model in `litellm/config.yaml`), proxy API key, and container-reachable proxy URL. |
| `SCIENCEHANDS_AGENT_SERVER_IMAGE` | Override the pre-built agent-server Docker image. |
| `SCIENCEHANDS_AGENT_SERVER_PORT` | Base port for runner workspace servers (integer 1–64487). |
| `SCIENCEHANDS_RUN_ROOT` | Root directory for session workspaces, registry, and poller state (default `~/.sciencehands_runs`). |
| `SCIENCEHANDS_TRIGGER_MIN_ASSOCIATION` | Who can trigger agents (`OWNER`, `MEMBER`, `COLLABORATOR`, `CONTRIBUTOR`, `NONE`); see [Who can trigger ScienceHands?](#who-can-trigger-sciencehands). |
| `SCIENCEHANDS_TRIGGER_RATE_LIMIT` | Max triggers per GitHub user per 60 seconds (default `5`; `0` disables). |
| `SCIENCEHANDS_RUNTIME_STATUS` | Enable/disable transient `<runtime_status>` headroom notices (default `true`; see [Runtime budget awareness](app-internals.md#runtime-budget-awareness)). |
| `SCIENCEHANDS_RUN_TIMEOUT_SECONDS` | Host wait timeout per agent run in seconds, or `inf` (default `9000`). |

### Important CLI options

Common options for `sciencehands start --repo OWNER/REPO`:

| Flag | Meaning | Default |
|---|---|---|
| `--repo OWNER/REPO` | Repo to monitor (auto-inferred from git remote if omitted) | |
| `--agent-role` | Top-level role for poller routing | `coadvisor` (or `simulated_research_advisor` (experimental)) |
| `--agent-role-config` | Role config YAML filename under the selected role | `default.yaml` |
| `--execution-environment` | Profile name from the selected role YAML | `default` (or `level1_auto_approve.yaml` for the `simulated_research_advisor` (experimental))|
| `--interval` | Polling interval in seconds | `10` |
| `--mention` | Mention token trigger | `@sciencehands` |
| `--clear-sessions` | Stop sessions (containers first) and clear this repo's registry, run artifacts, and poller state | |
| `--dry-run` | Poll and route without launching or acting (poll watermarks still advance)| |
| `--with-simulated-research-advisor` | Start a companion simulated advisor. Available through `sciencehands start`, not directly through `app.py`. | |
