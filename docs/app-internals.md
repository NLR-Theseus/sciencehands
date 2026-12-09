# ScienceHands App Internals

This page explains how the `sciencehands/app` daemon, session manager, and
per-session runners work under the hood. For day-to-day setup and CLI
operations, see [Running the app](app.md). For the full module map, see
[Platform Overview](overview.md#core-modules).

## Architecture and routing

### Operational picture

At runtime, the daemon ([`sciencehands/app/app.py`](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/app.py)) acts as a GitHub event
router for one repository:

1. Poll GitHub for mentions, labeled issues/PRs, pinned-discussion mentions,
   and periodic heartbeats.
2. Route triggers to the inbox of the repo's top-level agent session (usually
   `coadvisor`).
3. Scan session outboxes each poll cycle and execute inter-agent actions
   (delegating to cosolvers or SWE-agents, passing messages).
4. Persist session records, poller state, and token-usage snapshots for
   recovery and monitoring.

To launch the daemon directly (skipping settings files and host checks, so
export required env vars first):

```bash
python sciencehands/app/app.py --repo OWNER/REPO --dry-run
```

At startup, [`sciencehands/app/role_config.py`](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/role_config.py) validates top-level daemon keys
in the main role YAML (`max_cosolvers` is required and `>= 1`; `max_swe_agents`
defaults to `4` and `0` disables delegation — see
[Role-level runtime controls](agent-team-harness.md#role-level-runtime-controls)).
Team overlay installation and mounting are covered in
[Team overlay resolution](agent-assembly.md#team-overlay-resolution).

### Roles and routing model

Two deployment layouts are supported:

- **Full `coadvisor` + `cosolver` + `swe-agent` split (default):**
  - `coadvisor`: one repo-scoped session handling all incoming GitHub triggers
    and team heartbeats.
  - `cosolver`: one persistent session per delegated issue
    (`sh_cosolver_<repo>__issue<N>`), capped per repo by `max_cosolvers`.
    Re-delegating to an issue that already has a cosolver queues follow-up work
    in its inbox without restarting it.
  - `swe-agent`: short-lived, one-shot session (`sh_swe_<repo>__<ts>`) for
    small non-scientific engineering tasks, delegated via
    `delegate_to_swe_agent` and capped by `max_swe_agents`. It uses the
    `swe_agent` MCP server ([`thes_mcp/swe_agent/mcp_server.py`](https://github.com/NLR-Theseus/sciencehands/blob/main/thes_mcp/swe_agent/mcp_server.py)) for branch/PR
    plumbing and is intentionally omitted from the team roster.
- **Single `cosolver` mode:** `--agent-role cosolver` runs one top-level
  cosolver directly without a coadvisor, using synchronous sub-agent delegation.

## Session lifecycle and control plane

### Session runtime layout

Session workspaces, registries, and poller state default to
`SCIENCEHANDS_RUN_ROOT` (default `~/.sciencehands_runs`):

```text
~/.sciencehands_runs/
  repos/
    OWNER__REPO/
      sessions.json
      daemon-state.json
      daemon-state-simulated_research_advisor.json
  sh_coadvisor_OWNER__REPO/
    initial_trigger.json
    status.json
    usage.json
    inbox/
    outbox/
  sh_cosolver_OWNER__REPO__issue42/
    initial_trigger.json
    status.json
    usage.json
    inbox/
    outbox/
```

- `sessions.json` is shared by a repository's roles; poller-state files
  (`daemon-state*.json`) are separate per repo and role (holding watermarks,
  seen-event IDs, heartbeat state, and cached discussion ID).
- Explicit overrides (`--session-registry` / `SCIENCEHANDS_SESSION_REGISTRY`,
  `--state` / `STATE_PATH`) take precedence, and concurrent daemon roles must
  use distinct state paths.
- `--clear-sessions` stops only the selected repo's agents and removes its
  session rows, directories, and starting role's poller state without touching
  other repositories.

### Control plane mechanics

Run control ([`sciencehands/app/control.py`](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/control.py)) uses one JSON file per repo under `~/.sciencehands_control`
(override with `SCIENCEHANDS_CONTROL_DIR`), written atomically by the CLI and
polled by both the daemon (~1s slices) and runners (~5s inbox pass):

```json
{"repo": "o/r", "mode": "paused", "issues": {"12": "running"}, "stopped_sessions": []}
```

- **While held (`paused` or `stopped`):** the daemon keeps polling GitHub so
  nothing is missed. Triggers for existing sessions wait in their inboxes;
  triggers that would start a new session are saved to a per-repo pending spool
  (`<owner>__<repo>.pending.json`, tagged by daemon role) and replayed on
  resume. Heartbeats are skipped while held, and outbox actions wait in place
  (permanent failures move to `outbox/errors/`).
- **Soft vs. hard holds:** `pause` is enacted by each runner calling
  `conversation.pause()` between steps while keeping containers alive (paused
  sessions still count toward concurrency caps). `stop` is enacted by
  [`SessionManager`](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/session_manager.py) reaping containers and `tmux` sessions.
- **Locking and safety:** A per-session runner lock ([`sciencehands/app/runner_lock.py`](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/runner_lock.py)) prevents duplicate runners,
  and short repo lifecycle locks serialize control transitions, trigger
  handoffs, and teardown without blocking GitHub polling or Docker builds.
  Missing first-run control state defaults to `running`, whereas corrupt
  control or conversation-epoch files fail closed until explicitly recovered.

### Crash recovery and reset teardown

Crash recovery is always explicit — the daemon never bulk-restarts crashed
sessions on boot:

1. On startup and every poll cycle, [`SessionRegistry.reconcile_tmux()`](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/session_manager.py) marks
   any session whose `tmux` session vanished as `CRASHED` and notifies the
   repo's `coadvisor` (`session_crashed`).
2. Neither a crash nor issue-close retirement authorizes automatic restart;
   only a verified operator `stop` records resume eligibility.
3. On `resume`, `SessionManager.start_session()` restarts eligible cosolvers
   newest-first up to `max_cosolvers` (leaving any over the cap queued).
   Stopped `swe-agent` sessions never auto-restart on repo/issue resume —
   either re-delegate or pass `resume --session-id ID`.

**Reset teardown and leaked-container cleanup ([`reset-repo`](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/reset_repo.py)):**

- `reset-repo` tears down containers **before** killing `tmux` sessions
  (killing `tmux` first can leak detached containers), then asks Docker
  directly for any running `agent-server-*` containers whose bind-mounted
  `<run_root>/<session_id>/agent_conversations` path matches this exact repo
  (anchored on session-id grammar so `o/r` never matches `o/r_staging`).
- During the reset, the repo is held at `stopped` so a polling daemon cannot
  react to reset churn. On exit (`finally`), the prior control state is
  restored, killed sessions are dropped from resume eligibility, and pre-reset
  spooled triggers are discarded while keeping triggers created by the reset
  (such as the new setup PR).
- If teardown fails or resource state is unknown, `reset-repo` aborts before
  mutating GitHub and leaves a `reset: failed` safety hold that ordinary
  `start`/`resume` cannot clear; resolve the error and retry `reset-repo`.

### Execution health and recovery notices

- **Runner status vs. execution status:** The viewer and transcript issues
  ([`sciencehands/app/transcript.py`](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/transcript.py))
  report runner lifecycle (`idle`, `running`, etc.) separately from OpenHands
  conversation health ([`sciencehands/app/conversation_health.py`](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/conversation_health.py):
  `execution_status` from the latest `ConversationStateUpdateEvent`, falling
  back to `runner-outcome.json` on runner exceptions). A zero-progress return is
  flagged as "no observed progress" rather than healthy completion.
- **Recovery notices:** ([`sciencehands/app/recovery_notifications.py`](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/recovery_notifications.py))
  When an explicit user mention of the Co-Advisor ends in
  SDK `error`/`stuck`, a runner exception, or a terminal turn with no observed
  progress, the daemon posts a **recovery needed** comment on the originating
  issue, PR, review thread, or Discussion without calling the LLM. Per-trigger
  state under `<session>/recovery_notifications/` and a hidden comment marker
  prevent duplicates across restarts and retries.

## Runner loop and inter-agent messaging

### Communication in `base_runner.py`

1. **Initial turn:** `run_agent_session(...)` in [`sciencehands/app/base_runner.py`](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/base_runner.py) loads `initial_trigger.json`,
   fetches live issue/PR thread context when applicable, builds the prompt, and
   starts the conversation in a background thread (`_ConversationRunner`).
2. **Main loop:** Each long-lived runner continuously:
   - Moves `/workspace/outbox/*.json` from the container into the host session
     `outbox/` directory.
   - Reads new `inbox/trigger_*.json` files in arrival order, refreshes thread
     context, and injects them via `conversation.send_message()`. The
     `coadvisor` waits for its active turn to finish before injecting the next
     message; `cosolver` sessions accept mid-turn injection; `swe-agent`
     sessions are one-shot and do not watch an inbox.
   - Periodically writes cumulative token usage to `usage.json` and updates
     `status.json` (`starting`, `running`, `idle`, `stopped`).

### Outbox action protocol

Tools in [`sciencehands/tools/communication.py`](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/tools/communication.py) write JSON action files to
`/workspace/outbox`. Each poll cycle, the daemon executes them through
[`sciencehands/app/actions.py`](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/actions.py):

| Action | Produced by | Daemon effect |
|---|---|---|
| `launch_cosolver` | Coadvisor `async_delegate_tool` | Routes a `cosolver_task` trigger to start or reuse the issue's cosolver |
| `launch_swe_agent` | Coadvisor `delegate_to_swe_agent` | Starts a fresh ephemeral `swe-agent` session (subject to `max_swe_agents`) |
| `message_coadvisor` | Cosolver `message_coadvisor` | Delivers a follow-up trigger to the repo's coadvisor |
| `message_cosolver` | Coadvisor `message_cosolver` | Delivers a follow-up trigger to the target issue's cosolver |

## Runtime limits, auth, and cost accounting

### Runtime budget awareness

Enabled by default (`SCIENCEHANDS_RUNTIME_STATUS=false` disables it; implemented
in [`sciencehands/runtime_status.py`](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/runtime_status.py)). When
token or event usage first crosses 50%, 75%, or 95% of the summarizing
condenser's configured limits, ScienceHands appends one transient
`<runtime_status>` message (not persisted in history or condenser inputs, so
prompt caching stays intact) reporting UTC time, token/event headroom,
remaining run iterations (SDK default 500 per run), and approximate time until
`SCIENCEHANDS_RUN_TIMEOUT_SECONDS` (default `9000`s, or `inf` for unlimited).
Thresholds fire once per compaction cycle and rearm after compaction.

**Numeric settings validation:** Numeric settings are validated centrally in
[`sciencehands/settings.py`](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/settings.py) at launch, on
settings writes, and in direct daemon/runner/container entrypoints (`nan`,
negative infinity, and malformed strings are rejected):

| Setting | Accepted range |
|---|---|
| `SCIENCEHANDS_GH_APP_INSTALLATION_ID`, `SCIENCEHANDS_TEAM_RENDER_APP_ID` | Positive integers |
| `SCIENCEHANDS_AGENT_SERVER_PORT` | Integer 1–64487 (reserves session offsets) |
| `SCIENCEHANDS_RUN_TIMEOUT_SECONDS` | Positive seconds or `inf` |
| `MCP_TOOL_TIMEOUT_SECONDS` | Positive integer seconds |
| `SCIENCEHANDS_CONDENSER_MAX_SIZE_OVERRIDE` | Integer >= 7 |
| `SCIENCEHANDS_CONDENSER_MAX_TOKENS_OVERRIDE` | Positive integer |
| `REQUEST_TIMEOUT` | Positive finite seconds |
| `SCIENCEHANDS_TRIGGER_RATE_LIMIT` | Integer >= 0 (`0` disables) |

### Token rotation and Team Renderer internals

**GitHub App token rotation:**

```text
private key (.pem) ──sign──▶ JWT (≤10 min) ──▶ installation token "ghs_…" (1 hour)
```

`app.py::setup_github_auth` creates an `InstallationTokenManager`
([`sciencehands/app/gh_app_auth.py`](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/gh_app_auth.py)), and the poll loop re-mints tokens ~10 min
before expiry. Each token is written atomically to `$SCIENCEHANDS_AUTH_DIR/gh_token`
(`0600` for host processes) and `$SCIENCEHANDS_AUTH_DIR/container/gh_token`
(`0644` inside the `0700` outer dir). Only the inner `container/` directory is
bind-mounted read-only at `/run/sciencehands_auth` so container UID 10001 can
read rotations without exposing tokens to other host users.

Two details matter:
- **Mount the directory, not the file:** atomic rename swaps the inode, which a
  file bind-mount would pin to the expired first token.
- **File wins over env:** MCP tools ([`load_github_token()`](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/github.py)), the `git`
  credential helper, the `gh` wrapper, and `.bashrc` all re-read the token file
  at point of use instead of relying on stale container-start env vars.

**Team Renderer workflow wiring:**

- [`render_team.yaml`](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/team/scaffold/workflows/render_team.yaml) mints a short-lived installation token from the
  `TEAM_RENDER_APP_ID` and `TEAM_RENDER_APP_PRIVATE_KEY` Actions secrets via
  `actions/create-github-app-token@v1`. `actions/checkout` uses
  `persist-credentials: false` so `github-actions[bot]` never overrides the
  bypass App on push.
- Discussion sync uses GraphQL with `discussions: write` (both the App and its
  repo installation must have accepted that permission).
- Before modifying shipped scaffold scripts, format and test them:

  ```bash
  uvx ruff check --fix sciencehands/team/scaffold/scripts
  uvx ruff format sciencehands/team/scaffold/scripts
  python -m pytest tests/team -q
  ```

### Token usage and cost tracking

Cost tracking is best-effort observability and never stops execution:

- **Session snapshots & banking:** Runners write cumulative usage to
  `<session>/usage.json` every ~40s; the daemon prints a cross-session table
  every ~60s (flagging snapshots older than 5 min as stale). Before restarting
  a session, `SessionManager` banks prior totals in `sessions.json` so
  cumulative spend survives restarts. On each Co-Advisor heartbeat,
  [`sciencehands/app/cost_tracker.py`](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/cost_tracker.py)
  updates one deterministic cost-tracker comment on the pinned Team Discussion
  (grouping spend by cosolver identity; coadvisor and SWE-agent share the
  Co-Advisor bucket).
- **Open Deep Research (ODR) accounting:** ODR returns provider token counts in
  `structuredContent.usage`, which [`sciencehands/odr_usage.py`](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/odr_usage.py) records under
  `odr:<conversation_id>:<model>` rows (deduplicated by per-call accounting ID,
  including subagent ODR rows rolled up to the parent). USD costs are estimates
  from LiteLLM's pricing catalog (unknown models retain token counts without
  inventing a price; search API fees are excluded).
- **Live ODR accounting probe:**

  ```bash
  docker build -f docker/Dockerfile -t sciencehands-odr-cost-accounting:live .
  SCIENCEHANDS_AGENT_SERVER_IMAGE=sciencehands-odr-cost-accounting:live \
    .venv/bin/python tests/agents/odr_mcp_tool_integration.py
  ```