# ScienceHands App

The `sciencehands/app` package runs a GitHub repository-scoped cowork daemon. It watches one GitHub repository, detects triggers, and routes work into long-lived OpenHands sessions managed by `tmux`.

## Example launch paths

```bash
sciencehands start --repo OWNER/REPO --agent-role coadvisor --execution-environment default
```

```bash
# The daemon directly: skips settings files and host checks, so export what it needs first.
python sciencehands/app/app.py --repo OWNER/REPO --dry-run
```

## Operational picture

At runtime, the app behaves like a GitHub event router:

1. Poll GitHub for trigger events at intervals.
2. Route triggers to the inbox of a repo-scoped top-level agent session.
3. Agent reacts to the trigger and responds by posting comments to GitHub issues.
4. Persist session/state metadata for recovery and inspection.

Before sessions are launched, the daemon loads the selected role config and
validates its top-level capacity settings. The runner then resolves the active
team role config from `_active_team.json` when a contributed overlay is
installed. In a developer checkout, `SCIENCEHANDS_TEAM` causes the runner to
materialize the requested variation and mount the generated science layer into
the agent container. Docker images remain generic; team selection happens at
runtime through the Developer overlay. See [Agent Team Harness](agent-team-harness.md)
and [Agent Model](agent.md) for the configuration and deployment details.

### Asynchronous delegation

The app also supports async (fire-and-forget) inter-agent communication via inbox/outbox files for agent teams: The app scans and executes agent outbox actions each poll cycle.

### Runtime budget awareness

Runtime budget awareness is enabled by default. Set
`SCIENCEHANDS_RUNTIME_STATUS=false` to disable it. When enabled, a fresh
`<runtime_status>` user message is appended only when token or event utilization
first reaches 50%, 75%, or 95% of the summarizing condenser's configured limits
(50%, 25%, or 5% headroom remaining). Each threshold is reported once per
compaction cycle, shared across both resources. Crossing several thresholds in
one step produces one message. Failed completion requests do not consume
notifications; the previous threshold and compaction cycle are restored for retry.
Notifications rearm after compaction, not on a new
trigger or run in the same conversation object; restarting the agent server
resets this in-memory notification state. Below 50% utilization no block is sent.
It is transient: it is not persisted in
conversation history or included in condenser requests, and the existing
history prefix remains unchanged for prompt caching.

The block reports UTC time, estimated token headroom and event headroom to the
summarizing condenser's configured thresholds, remaining run iterations
(including the current step), and estimated time until the host wait timeout.
Compression is eligible when either threshold is **exceeded**, not merely
reached; event-only compression may be deferred. Token headroom uses the SDK's
active-view tokenizer estimate, not exact provider capacity or cumulative usage.
Unavailable token estimates are explicitly marked unavailable.

The SDK defaults to 500 iterations **per run**, including compression-only
steps. Counters reset when a new run starts, not when a message arrives during an
active run. `SCIENCEHANDS_RUN_TIMEOUT_SECONDS` defaults to 9000 seconds in the
runner; this limits the host's wait, **not** server execution. The countdown is
approximate because the server starts after the host dispatches the request.
Set `SCIENCEHANDS_RUN_TIMEOUT_SECONDS=inf` to disable the host wait timeout;
the runtime block then reports `unlimited`. Run iteration limits still apply.
Timeout values must be positive seconds or positive infinity (`inf`).
Zero, negative values, `nan`, and invalid strings are rejected before dispatch,
even when runtime budget awareness is disabled.
Local runs and delegated conversations without their own host deadline report
the wait budget as unavailable. This setting does not change limit enforcement.
Use an agent-server image containing this change for Docker execution.

### Numeric settings validation

Numeric settings are validated centrally before launch, on settings-file writes,
and when refreshed for new runners. Direct daemon, runner, and agent-server
entrypoints also reject invalid numeric environments. Invalid condenser overrides
raise an error instead of silently selecting a default.

| Setting | Accepted range |
|---|---|
| `SCIENCEHANDS_GH_APP_INSTALLATION_ID`, `SCIENCEHANDS_TEAM_RENDER_APP_ID` | Positive integers |
| `SCIENCEHANDS_AGENT_SERVER_PORT` | Integer 1–64487 (reserves session offsets and fallback ports) |
| `SCIENCEHANDS_RUN_TIMEOUT_SECONDS` | Positive seconds or `inf` |
| `MCP_TOOL_TIMEOUT_SECONDS` | Positive integer seconds |
| `SCIENCEHANDS_CONDENSER_MAX_SIZE_OVERRIDE` | Integer at least 7 |
| `SCIENCEHANDS_CONDENSER_MAX_TOKENS_OVERRIDE` | Positive integer |
| `REQUEST_TIMEOUT` | Positive finite seconds |
| `SCIENCEHANDS_TRIGGER_RATE_LIMIT` | Integer 0 or more (0 turns the limit off) |

Fractional seconds are supported only for the two floating-point timeout
settings. Integer settings reject fractional and exponent notation. `nan`,
negative infinity, overflow to infinity, and malformed numeric strings are
rejected. Empty settings retain the existing unset/fallback behavior. Boolean
switches are not numeric quantities and retain their existing syntax.

## Key modules

| Module | Purpose |
|---|---|
| `sciencehands/app/app.py` | Main poll loop, trigger collection, routing, and outbox action execution |
| `sciencehands/app/session_manager.py` | Session registry, tmux lifecycle, and trigger delivery |
| `sciencehands/app/base_runner.py` | Per-session agent runner with inbox/outbox bridge and async communication loop |
| `sciencehands/app/actions.py` | Executes action protocol (`launch_cosolver`, `message_coadvisor`, `update_status`, `close_session`) |
| `sciencehands/app/data_models.py` | Trigger, session, and routing data shared across app modules |

## Roles and routing model

Sessions are repo-scoped with a main agent. 


### Single `Cosolver` role as top-level collaborative agent

- `cosolver`: top-level agent that refines goals, plans, and synchronously delegates work to sub-agents for specialized tasks (e.g. EDA). The coadvisor role is not used in this model. This allows for more complex workflows with multiple agents collaborating without a coordinator.

### Full `Coadvisor` + `Cosolver` split - Asynchronous delegation

- `coadvisor`: one coordinator session per repo (default top-level cowork role). Repo-scoped — one session handles all issues in the repo.
- `cosolver`: worker sessions scoped to `(repo, issue)` — one cosolver per GitHub Issue the coadvisor delegates work to. The number of live cosolvers per repo is capped by `max_cosolvers`, sourced from the main role's config YAML (see Role config and profiles).
- `swe-agent`: a generic SWE sub-agent for **small, non-scientific** tasks (dependency bumps, config/CI tweaks, small refactors, lint/test/doc fixes). The coadvisor delegates to it via `delegate_to_swe_agent`. It is **ephemeral per task** (a fresh `sh_swe_<repo>__<ts>` session per delegation, not reused), branches and opens its own PR (reusing the `github_research` MCP server's `task_intake` + `open_or_update_pull_request`), and is **intentionally not shown on the team roster**. Concurrency is capped per repo by `max_swe_agents` (default 4; `0` disables delegation).

Cosolver routing is per-issue: a `launch_cosolver` action for an issue that already has a cosolver is delivered to that session's inbox (enqueuing follow-up work even while it is running); a delegation for a *different* issue spawns a separate cosolver, subject to the `max_cosolvers` cap. Session ids are stable across daemon restarts (`sh_cosolver_<repo>__issue<N>`) so a re-delegation reuses the same session and workspace.

Top-level trigger routing in `app.py` sends GitHub triggers to the configured top role (`--agent-role`, typically `coadvisor`). In asynchronous delegation mode, cosolvers are launched by a async action tool call, not directly by poller triggers.

### Crash recovery and restart semantics

Crash handling and restart are trigger-driven, not bulk auto-restart at daemon boot.

1. On daemon startup and each poll cycle, `SessionRegistry.reconcile_tmux()` checks tracked sessions; if a tmux session vanished, that session is marked `CRASHED`.
2. The daemon notifies the repo coadvisor about newly crashed worker sessions (`session_crashed`) so it can update the issue and re-plan.
3. A crash or issue-close retirement does not authorize restart. A verified
   operator stop records resume eligibility; a later resume or delegation can
   then restart the same persistent session in its stable workspace.
4. `SessionManager.start_session()` launches that runner only after the control
   hold is released, teardown is complete, and the role's concurrency limit allows it.
   Pending cosolvers resume in newest-created-first order (session ID breaks ties).
   Sessions over the limit remain pending until capacity becomes available.
5. Issue-close retirement stops the issue's cosolver and notifies the coadvisor.
   Later work remains queued until an operator explicitly recovers the session.
   Stopped SWE sessions are never automatically restarted by `start` or a
   repository/issue-wide `resume`. Re-delegate the task through the coadvisor for a
   fresh session, or explicitly request `resume --session-id ID` for the stopped session.

In short: recovery is authorized by explicit operator intent, not inferred from
new work or a terminal health status.

## Run control (pause / stop / resume)

`sciencehands start` occupies its own terminal. To hold or release a running daemon, use the
`sciencehands` command from a **second** terminal:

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

It is a console script (`[project.scripts]` in pyproject.toml → `sciencehands.cli:main`),
generated into the venv's `bin/` at install time, so an activated venv needs no path or
alias. `python -m sciencehands.cli` is the equivalent fallback for a checkout that has
not been reinstalled since the entry point was added.

| Flag | Meaning | Accepted by |
|---|---|---|
| `--repo OWNER/REPO` | Which repo to control. Defaults to the last repo started or successfully controlled; **required** for `reset-repo` | all |
| `--issue N` | Hold or release just that Issue's cosolver, leaving the rest of the repo working. Recorded as a per-issue override, which `status` prints under `per-issue overrides:` | `pause`, `stop`, `resume` |
| `--session-id ID` | Authorize one stopped SWE session to restart, subject to `max_swe_agents`. Does not release repository/issue holds; cannot be combined with `--issue`. | `resume` |
| `--note "why"` | Reason for the hold, echoed back by `status` | `pause`, `stop` |

The selection is stored in `SCIENCEHANDS_CONTROL_DIR` and shared across terminals.
An explicit successful control command selects its repo; starting a daemon selects
its normalized repo once startup succeeds. Existing installations without a saved
selection use their most recently modified control file. This default does not
change how `start` infers its repo from the Git remote.

**`resume` does not take into account changed sciencehands config settings.** For changing settings then resume see
[Resetting one session's conversation](#resetting-one-sessions-conversation).

`resume` releases control holds; it does not by itself authorize a crashed session
to restart. When a selected crashed session has no resume-eligibility record, the
CLI warns that it will not restart and prints the stop/wait/resume recovery steps.

`status` takes no `--issue` — it is a whole-repo view and lists every per-issue
override it finds. `reset-repo`'s own flags are in [Resetting a repo](#resetting-a-repo).

| | `pause` (soft) | `stop` (hard) |
|---|---|---|
| Effect on the agent | Finishes the step it is on, then waits | Killed now |
| Container / tmux | Stay up | Reaped |
| Resume cost | Instant — conversation still in memory | Full restart: container boot, fresh clone, MCP dep install |
| Mid-tool-call work | Completes | Lost (the step is not replayed) |
| Agent's checkout | Untouched | Discarded with the container; re-cloned on the default branch |

**A soft pause continues the live conversation.** A verified operator stop
records resume eligibility only for work that was not already completed; a
crash by itself or issue-close retirement does not grant it. A completed
one-shot SWE task is not replayed by a repo-wide resume. Stopped SWE sessions
require `resume --session-id ID`, or coadvisor re-delegation into a fresh session.
Soft-paused live SWE sessions still unpause normally.
Both cosolver and SWE restart paths honor their configured concurrency limits;
starting, idle, waiting, and paused sessions all occupy slots. Hard-stopped
sessions keep their stable session id, so
the restarted runner reuses the same host
workspace (`~/.sciencehands_runs/<session id>`), the same issue context, and the
same deterministic conversation id, reloading its prior history from the
host-mounted event store instead of starting cold.

What a hard stop does **not** preserve is the agent's checkout. The clone lives
inside the container at `/workspace/project/<repo>`, which is never bind-mounted
from the host, so reaping the container discards it — along with anything committed
but not yet pushed. The restarted runner clones again and lands on the default
branch; the branch it had been working on survives only on GitHub, and the agent
has to check it back out (its reloaded history names it). None of that applies to
`pause`, which leaves the container and its clone alone.

### What "held" means for the daemon

The daemon keeps polling GitHub while held, so nothing is missed, but it starts
no agent work:

- Triggers for a session that already exists are written to its inbox as usual.
  The *runner* is what declines to act on them until resume, so they drain in
  arrival order.
- Triggers that would have to **start** a session are written to a spool
  (`~/.sciencehands_control/<owner>__<repo>.pending.json`) and replayed on
  resume — the poll cursor has already advanced past them, so without this the
  work would be silently dropped. The shared spool records daemon-role ownership,
  so coadvisor and simulated-advisor daemons do not consume one another's work.
- Team heartbeats are skipped while held. Outbox actions remain queued until
  their target is eligible and the hold is released.

Inbox triggers are written atomically before the runner is woken. If its tmux
session is missing, the accepted inbox file remains for recovery instead of
being discarded. Outbox actions remain queued until successful handling;
held actions wait, while malformed or permanent failures are moved to
`outbox/errors/` for inspection. Reset advances the work generation and
invalidates stale queued work. Polling GitHub and creating Docker workspaces do
not hold the repository lifecycle lock; only short ownership and handoff
transitions use it.

### How it works

The [proposed session lifecycle contracts](./session-lifecycle.md) describe
planned guarantees for command completion, reset safety, and shared lifecycle
ownership. They are a design proposal, not a description of implemented behavior.

A per-repo JSON control file under `~/.sciencehands_control` (override with
`SCIENCEHANDS_CONTROL_DIR`), written atomically by the CLI and polled by both
loops. File-based on purpose: it matches how the daemon already talks to its
sessions (inbox/outbox, the session registry, the `SHUTDOWN` sentinel) and needs
no port, socket, or signal handler to reach processes in separate tmux panes and
containers.

```json
{"repo": "o/r", "mode": "paused", "issues": {"12": "running"}, "stopped_sessions": []}
```

`mode` applies to the daemon and every session for the repo; an entry in `issues`
overrides it for that Issue's cosolver, including re-enabling one agent under a
repo-wide pause.

Launches and initial execution recheck the effective hold. Held delegations stay
queued, and waiting for an active turn does not prevent a runner from observing
pause. The daemon forwards its resolved run/control paths to new runners.

A stable runner lock rejects duplicate ownership, and one daemon per repo/role
owns polling. Repo lifecycle locks serialize control transitions, trigger
handoffs, outbox actions, and teardown/reset side effects; they are not held
during GitHub polling, Docker workspace construction, or runner waits for resume.
A launcher records its exit separately: a replacement waiting for ownership
remains `starting`, without replacing the runner lock inode. Inbox deduplication
keys are recorded only after successful conversation handoff.
Each poller-state file has one owning repo/role. Concurrent daemon identities
must use distinct existing `--state`/`SCIENCEHANDS_STATE_FILE` paths; shared-path
conflicts are errors, not overwrites. Unattributed legacy poller state is not
deleted by session clearing.

Division of labour: a **soft** hold is enacted by each runner itself —
`conversation.pause()` is honored between agent steps, which the daemon cannot do
from outside the conversation — while a **hard** hold is the daemon's job, since
reaping containers and tmux panes is what `SessionManager` owns. The daemon marks
`SessionStatus.PAUSED` for visibility; a paused session still counts as *active*,
so no duplicate cosolver is spawned for an Issue whose agent is merely held.

An explicit stop also cleans up crashed sessions and verifies that their runner
and attributed containers are gone. Failed observation or teardown remains an
error, not a completed stop; repeat the stop after resolving the error.
Conversation reset checks actual resources again after confirmation and refuses
unknown liveness. A request being saved is not proof that teardown has completed.

Latency: the daemon sleeps its poll interval in 1s slices and returns early when
the control file changes, so a command lands in ~1s; runners pick it up on their
next inbox pass (~5s). Missing first-run control state defaults to `running`;
malformed or unreadable existing control state requires explicit recovery rather
than silently releasing a hold. Corrupt conversation epoch state likewise
blocks startup/reset instead of selecting a retired conversation.

## Resetting one session's conversation

A resumed session restores the agent it was **created** with. The agent server
looks up the conversation id, finds it, and attaches; the agent this runner just
built is never sent (`RemoteConversation.__init__` assembles the `agent` payload
only on the create path). So changing the model, a prompt, the tool list, an MCP
server or the team overlay has no effect on an existing session.

Only the model case is loud — LiteLLM rejects an unknown alias with a `400
Invalid model name`. Every other kind of drift is silent: the session simply
keeps running the old agent.

The runner therefore fingerprints the agent spec at startup and compares it with
what the live conversation was created with. On a difference it refuses to start
and names the fields:

```
the persisted conversation was built with a different agent spec, and the agent
server restores the saved one — this runner's agent would be ignored:
  llm.model              'litellm_proxy/claude-sonnet-4-6' -> 'litellm_proxy/gpt-5-mini'
  team.variation         'SH_DEFAULT_TEAM_0' -> 'SH_CFD_TEAM_0'
Run `sciencehands reset-conversation --repo OWNER/REPO` ...
```

```bash
sciencehands stop --repo OWNER/REPO                 # the command refuses while it runs
sciencehands reset-conversation --repo OWNER/REPO
sciencehands resume --repo OWNER/REPO
```

When cosolver sessions also exist, target the coadvisor conversation with
`sciencehands reset-conversation --repo OWNER/REPO --coadvisor`.
SWE-agent conversations are persisted too. When an issue has multiple sessions,
use `sciencehands status --repo OWNER/REPO` to find the session ID and select
it with `sciencehands reset-conversation --repo OWNER/REPO --session-id ID`.
`stop` still acts on the whole issue, or the whole repo for a session without an issue.
Release that hold before using `resume --session-id ID` to restart a stopped SWE session.
Resetting a conversation starts it without its previous history; a completed
SWE-agent is not automatically relaunched. Re-delegation with the original task
is preferable when its conversation history has been reset.

**Nothing is deleted.** The conversation id is derived from the session key plus
an *epoch*; a reset bumps the epoch, so the next run derives a different id and
the server creates a fresh conversation. The retired one keeps its own id and
stays on disk under `<workspace>/agent_conversations/`. Restoring it is
decrementing `epoch` in `.sciencehands_state.json`. Epoch 0 reproduces the
pre-epoch id exactly, so upgrading does not disturb live sessions.

| Flag | Meaning |
|---|---|
| `--repo OWNER/REPO` | Which repo's session to act on |
| `--issue N` | Target a session associated with this issue; multiple matches require a more specific selector |
| `--coadvisor` | Target the coadvisor |
| `--session-id ID` | Target one exact session, including an SWE agent |
| `--yes` | Skip the confirmation prompt |

Each reset appends `{at, from_epoch, to_epoch, retired_spec}` to a `resets` list in
the state file, so what was retired and when is recorded without anyone typing it.

It refuses while the session is running rather than stopping it for you: a hard
stop discards the agent's container-local checkout, which is a decision worth
making with `stop` in front of you.

The same epoch mechanism covers a lost `.oh_secret_key`. That state cannot be
decrypted, so the runner steps over it with a bump instead of deleting it.

## Resetting a repo

```bash
sciencehands reset-repo --repo OWNER/REPO
```

Wipes the repo back to a blank slate with an open ScienceHands team-scaffolding PR
— the state a fresh run expects. It prints exactly what it is about to destroy and
asks `y/N` first:

```
About to reset  OWNER/test-repo

  default branch   main: 11 tracked file(s) -> force-pushed to a single commit (README only)
  other branches   3 -> deleted  [sciencehands/team-setup, team/roster-update-…]
  issues           3 (0 open, 3 closed) -> deleted
  pull requests    179 (0 open, 179 closed) -> closed (GitHub cannot delete PRs)
  discussions      1 -> deleted
  workflow runs    42 -> cancelled if still running, then deleted
  live sessions    2 -> stopped first  [sh_coadvisor_…, sh_cosolver_…]
  agent containers 3 -> reaped first  [a7c06073, f7774cee, 695898e8]

  then opens a fresh ScienceHands team-scaffolding PR, left open for you
  to review and merge onto main.

This rewrites history on the default branch and cannot be undone.
Stopping the agents reaps their containers and tmux panes; their
workspaces stay on disk, but anything they had not pushed is orphaned.
```

Order matters and is fixed: live agents on the repo are torn down first, then
unfinished GitHub Actions runs are cancelled, then discussions and PRs are cleared,
then the default branch is force-pushed to a single orphan commit (an orphan rather
than a revert, so old files are not recoverable from the log), then every other
branch is deleted, then issues are cleared, then every workflow run is deleted, and
only then is the scaffolding installed. Installing earlier would just get wiped, and
a stale `sciencehands/team-setup` branch would make the installer no-op. Issues come
after the wipe because the team-render workflow runs on issue events: deleting them
earlier would start fresh renders of the old tree. Once the default branch holds no
workflow, those events have nothing to run.

Workflow runs are cleared twice. Cancelling first stops a render run that is still in
flight from pushing generated files onto the wiped branch. Cancelling is asynchronous,
so the reset waits up to a minute for the runs to stop (force-cancelling halfway), and
if a run is still running after that, or the runs cannot be listed, it stops before
anything is wiped (listing the run ids when it has them). Deleting them after the wipe
also clears the runs left from before, and it means a run queued from the repo's
previous life, for example on a runner label that no longer exists, cannot hold the
workflow's concurrency group and stall the fresh setup's first run. Unfinished runs
are found by status, so one stuck behind many newer finished runs is not missed.
Managing runs needs the Actions permission, which the ScienceHands App usually lacks,
so the reset uses `SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN` or your own `gh` login,
the same admin credentials it uses to delete issues. App-authenticated reset calls
use the freshly minted host token rather than the daemon's published token cache,
which may be invalid after changing App permissions. A credential that can read runs
but not cancel or delete them is passed over for the next one. If the pre-wipe pass
cannot verify that all workflow runs have stopped, the reset exits early without
wiping GitHub content; agents may already have been stopped. The preview warns
about this even when the workflow-run count is known. After the wipe, unavailable
management credentials cause run deletion to be skipped with a warning.

The scaffolding arrives the way it does on a fresh repo: the installer
(`sciencehands/team/scaffold/install.sh`) pushes `sciencehands/team-setup` and opens
a setup PR, and **the reset leaves that PR open**. A reset repo is supposed to look
like a new one — blank default branch, seeded `team.json` waiting for review — and
merging the PR is also what switches the roster workflow on, since GitHub runs
workflows from the default branch only. So the scaffolding is removed from the
default branch by the wipe and comes back through the PR, not around it.

What the reset does guarantee is that the PR merges in one click. The default branch
is seconds old at that point, and anything that moves it before you merge — most
often a ScienceHands daemon still polling the repo — leaves the PR unmergeable:
`Base branch was modified`, or conflicts on the very files the scaffolding adds
(`TEAM.md`, `team.json`). So after the installer runs, the setup branch is
**replanted onto the current default head**: one commit whose tree is the scaffold
tree, parented on that head (`POST /git/commits` then `PATCH /git/refs/heads/…`
with `force=true`). There is nothing left for git to reconcile, so the PR cannot
conflict. A branch already sitting on the current head is left alone.

Mergeability is then confirmed before the command returns. GitHub computes it
asynchronously — the first read after a create or force-push always answers
`UNKNOWN` — so it is polled, and the report says which of the three answers came
back rather than assuming the good one:

```
  scaffolding           setup PR #313 open, merges cleanly
```

### Starting from another repo's content

```bash
sciencehands reset-repo --repo OWNER/REPO --copy-from SRC_OWNER/SRC_REPO
```

`--copy-from` gives the reset a starting point other than a lone README. The
default branch still ends up as one orphan commit, but that commit holds a
snapshot of the source repo's default branch: its files only, without its history.
Everything else is unchanged. Issues, PRs, discussions, branches and runs are
cleared, and the scaffolding arrives through the setup PR. The source repo is only
read, never written to. The source's own `README.md` is kept, and the default
README is written only when the source has none.

Two paths are left out of the copy: `.github/workflows/render_team.yaml`, because
the installer does nothing when the default branch already has it, and
`.github/team-discussion.json`, which names a discussion in the source repo. A
source `team.json` is kept, and the setup PR uses it rather than seeding a new one.

To start from a particular point in the source's history rather than the tip of its
default branch, add `--copy-ref` with a commit SHA (full or short), a tag, or a
branch:

```bash
sciencehands reset-repo --repo OWNER/REPO --copy-from SRC_OWNER/SRC_REPO --copy-ref 418d5847
```

Without `--copy-ref` only the tip is downloaded. With it, the source's full history is
cloned into a temporary directory to find the commit. That history stays local and
is deleted afterwards. The target still gets a single commit, and its message
records the exact source commit.

The source is cloned before the confirmation prompt, so a typo or an unreadable
repo stops the reset before anything changes, and the preview says what will be
copied:

```
  default branch   main: 9 tracked file(s) -> force-pushed to a single commit (content of iNAIADS/streamflow_ensembles@b2ac1602, 110 file(s))
```

The ScienceHands App is usually not installed on the source repo, so the reset
tries the App token first, then `SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN`, then
your own `gh` login. `SRC_OWNER/SRC_REPO` may also be given as a repo URL. When the
default branch is protected, the reset PR carries the snapshot instead of a blank
README.

### Live agents are stopped for you

Reset and session clearing use verified teardown regardless of a row's
`crashed`/`stopped` status. Unknown resource state or failed cleanup aborts before
GitHub mutation. A failed reset retains a visible `reset: failed` safety hold;
ordinary start/resume cannot release it. Explicitly retry `reset-repo` after
resolving the reported failure. This is recovery, not rollback.

Successful reset preserves newer operator requests and removes pre-reset
inbox/outbox/spool work and resume eligibility. Session clearing removes only
the selected repo's verified session rows/directories, not the shared run root.

A ScienceHands agent that keeps running through a reset is the one thing that can
undo it: it re-opens issues, pushes `TEAM.md`/`team.json` back, and moves the default
branch out from under the scaffolding install. So the reset stops them itself, before
it touches GitHub — the preview names them and the `y/N` prompt is your consent to
that teardown.

Each session gets the same teardown `sciencehands stop` performs: the detached
agent-server container first (killing tmux does not unwind the runner's
`with DockerWorkspace(...)` block, so a container reaped second is a container
leaked), then the tmux session. It is done from the `reset-repo` process rather than
delegated to the daemon, because there may not be a daemon alive to delegate to.
Session workspaces are left on disk — they are the only record of what the agents
did — but anything they had not pushed is orphaned.

That covers the sessions the registry knows about. **Docker is then asked
separately**, because the registry and resources can disagree. Older
`--clear-sessions` implementations deleted the registry and whole run root, where
each session's `container.id` lived, so a container cleared that way kept
polling GitHub with nothing left on the host able to name it. It is not, however,
anonymous — the runner bind-mounts `<run root>/<session id>/agent_conversations`
into it, so `docker inspect` still yields the session id, and the session id
contains the repo. Every running `agent-server-*` container that resolves to this
repo is reaped, whether or not any session row claims it. Attribution is anchored
on the session-id grammar rather than a substring test, so a repo whose name merely
starts with this one (`o/r` vs `o/r_staging`) keeps its agents; a container that
resolves to nothing is left running, since at that point there is no way to tell a
leak of ours from a container that is not ours to kill.

Both counts are in the report, and a gap between them is meaningful — it is exactly
the leak above:

```
  sessions stopped      2  [sh_coadvisor_…, sh_cosolver_…]
  containers reaped     3  [a7c06073, f7774cee, 695898e8]
```

Killing the sessions is not enough on its own, so for the duration of the reset the
repo is **held at `stopped`** in the run-control file. A daemon that is still polling
would otherwise route the reset's own churn — issues closing, the new scaffolding PR
— straight back into fresh sessions on a repo that is still being wiped. On the way
out the reset restores exactly the control state it found, per-issue overrides
included, so it neither resumes a repo you had paused nor leaves a running one held;
that restore is in a `finally`, so a reset that fails partway cannot wedge the daemon
with an invisible hold. Two things do *not* come back: the sessions it killed are
dropped from the resume record (their issues and branches no longer exist, so
`sciencehands resume` must not restart them onto the fresh repo), and triggers that
were already spooled are discarded, since they point at issues the reset deleted.
Triggers the reset itself generates — notably the scaffolding PR — are kept and
replay when the hold lifts.

| Flag | |
|---|---|
| `--yes` | Skip the prompt (scripted runs) |
| `--no-scaffold` | Leave the repo blank, install nothing |

`--repo` is **required** here, unlike the control commands — inferring the target
of an irreversible wipe from "the last repo you paused" is a footgun. The prompt
also refuses to read a non-TTY stdin, so a pipe cannot answer it; use `--yes`.

Two things GitHub will not let it do cleanly:

- **PRs cannot be deleted**, only closed. Closed PRs stay listed.
- **Issue deletion requires repo admin.** Without it the command closes issues
  instead — and the preview says so up front, rather than promising deletion.

This is the between-samples reset from our DiscoveryBench benchmark harness, which
needed every sample to start from an identical repo, made interactive and usable
outside a benchmark run.

## Trigger model

Trigger sources:

1. Mention match (default `@sciencehands`)
2. Label match (default `sciencehands`)
3. `discussion_comment` — a new comment on the pinned "Team Roster and Discussion" thread (team-management channel; coadvisor only)
4. `team_heartbeat` — a periodic, **daemon-originated** check-in to the coadvisor (not a GitHub event). Carries a digest of how the repo changed since the last beat (issues/PRs/commits via `since`-filtered queries) plus the live cosolver sessions, so the coadvisor can reconcile the roster/discussion in one batch and discover cosolvers without a PR per delegation. See *Heartbeat* below.

Trigger kinds `discussion_comment` and `team_heartbeat` are only emitted when the main role enables team management (`enable_team_management: true` in the coadvisor role config). GitHub Actions syncs issue assignments and work branches into `team.json` directly; those changes do not create daemon triggers.

The poller removes the generated token-usage footer before applying mention
matching.
Cost metadata therefore remains observability data and cannot retrigger the
daemon or pollute the agent's task context.

### Who can trigger agents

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

Anyone below the minimum who mentions ScienceHands gets an automated reply
saying who can ask (at most once an hour); their post starts nothing. If you
run a simulated research advisor on a public repo, add its account as a
collaborator.

### Rate limit per user

Every trigger polled from GitHub costs an agent turn, and on a public target
repo anyone can post. So the daemon accepts at most
`SCIENCEHANDS_TRIGGER_RATE_LIMIT` triggers (default 5) from one GitHub user in
any 60-second span. A trigger over the limit is dropped, not queued: the user
gets an automated reply in the same thread asking them to wait and post again,
at most once a minute, and the daemon log records each dropped trigger.
Set the limit to `0` to turn it off. It is off automatically with a simulated
research advisor (`sciencehands start --with-simulated-research-advisor`, or a
daemon started with `--agent-role simulated_research_advisor`): the advisor and
the agents answer each other in bursts, and throttling either would stall them.
The rate-limit notice carries a hidden marker so it can't be mistaken for an
agent's answer when deciding whether to post a recovery notice.

Only triggers from GitHub users count: comments, mentions, and labelled issues
or PRs. Tag pushes, heartbeats, agent-to-agent notifications, and replays of
triggers spooled while the repo was held are never limited. The count is kept in
memory and starts over when the daemon restarts.

### Heartbeat (team management)

The daemon fires the first `team_heartbeat` `time_to_first_heartbeat_minutes` after startup; `heartbeat_mode` sets the cadence after that:

- **`dynamic` (default):** the coadvisor calls `schedule_next_heartbeat(hours)` each beat; the daemon snaps it to `[min, max]` in `step` increments (default `[0.5, 6.0]`/`0.5`h), falling back to max if it doesn't.
- **`static`:** the daemon reschedules at a fixed `heartbeat_static_interval_hours`.

Cadence persists under `state["heartbeat"]`.

## Session runtime layout

Session workspaces, the session registry, and daemon poller state default to
`SCIENCEHANDS_RUN_ROOT` (default `~/.sciencehands_runs`). Set it in the shell or
host settings file to choose another location:

```bash
SCIENCEHANDS_RUN_ROOT=/path/to/sciencehands-runs sciencehands start --repo OWNER/REPO
```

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

Cosolver session directories are keyed by the GitHub Issue number (`sh_cosolver_<repo>__issue<N>`), so each delegated issue gets its own stable session/workspace.

`sessions.json` holds session records and is shared by a repository's roles.
Poller-state files hold watermarks, seen-event IDs, heartbeat state, and the cached
team discussion ID. Each repo and role has a separate poller-state file; the
coadvisor retains `daemon-state.json`, and the simulated advisor uses its own file.

Explicit overrides still win: `SCIENCEHANDS_SESSION_REGISTRY` / `--session-registry`
for the registry, and `STATE_PATH` / `--state` for daemon state. Command-line flags
take precedence over environment settings. Explicit state overrides must be distinct
for each repo and role. A simulated advisor launched with
`--with-simulated-research-advisor` uses its own default state path rather than
inheriting the main daemon's override. The viewer's `--run-root` reads every
repository's registry under that root (and a shared one not yet migrated) unless
`--registry` or `SCIENCEHANDS_SESSION_REGISTRY` names one file. `--clear-sessions`
removes the repo's sessions and the starting role's poller state after stopping
its agents; other repos' sessions and other roles' state are untouched.

**Upgrade note (per-repo files):** before, the run root had one shared
`sessions.json` and `daemon-state.json` for every repository. On a repository's first
daemon start after the upgrade, its rows move from the shared `sessions.json` into
`repos/OWNER__REPO/sessions.json`; the shared file is removed once no rows are left.
The shared `daemon-state.json` is not migrated, because it does not record which
repository it belongs to: each repository starts with fresh poller state, primed from
now, so mentions made while that daemon was stopped across the upgrade are not
replayed. `status` and `reset-repo` read the shared registry for a repository that
has not been migrated yet.

The older legacy files `~/.sciencehands_sessions.json` and
`~/.sciencehands_daemon_state.json` are not loaded at all.

### Reading execution health

The viewer index and session page show **runner status/detail** separately from
**execution status/detail**. Runner `idle` with “agent turn complete” describes the
runner's lifecycle in older deployments, not successful agent execution: the conversation can still
report SDK `error` or `stuck`. `unknown` is not a healthy result. Execution labels
include “no observed progress” when the latest user turn has no recorded actions
or agent text responses; this does not prove that no work occurred.

The conversation note identifies the current conversation or an archived
conversation displayed while a reset is pending. Execution health always
describes the displayed conversation, without replacing that note. JSON session
summaries expose `execution_status`, `execution_detail`, and `execution_label`;
live updates also refresh when execution details change without new events.

Transcript issues likewise show separate **Runner status** and **Conversation
execution** lines, plus execution details when available. They read only the
exact active conversation epoch, never a previous conversation's error. Status
text is redacted, escaped, and bounded to preserve GitHub's issue-body limit.

Execution status is read from the latest persisted OpenHands
`ConversationStateUpdateEvent` whose key is `execution_status`, in event sequence
order. A runner-observed exception is saved in that conversation's
`runner-outcome.json` if the event stream does not provide a newer outcome.
Starting another turn is not proof of recovery, and a zero-progress return is
not reported as “agent turn complete.” Errors remain visible after subsequent
runner polls. A fresh epoch starts with unknown health; an unresolved previous
conversation failure is shown separately while the new conversation has no
observed progress.

### Co-Advisor recovery notices

The daemon posts a **recovery needed** notice when an explicit user mention of
the Co-Advisor ends in SDK `error`/`stuck`, a runner exception, or a terminal run
with no observed progress. The notice goes to the triggering issue/PR, inline PR
review thread, or Discussion thread. Heartbeats and internal messages do not
produce notices, and paused/waiting/running conversations are not treated as
failed merely for taking no steps.
With conversation persistence disabled, progress is unavailable: normal returns
alone do not trigger recovery notices, but observed runner exceptions still do.

Notice delivery does not use the LLM or the unhealthy conversation. Per-trigger
records under the session's `recovery_notifications/` directory survive daemon
and runner restarts. A stable hidden marker on the GitHub comment also prevents
a duplicate if posting succeeded but acknowledgement/checkpointing failed.
GitHub errors are logged and delivery is retried on later daemon polls. An
already-posted bot reply on the same surface suppresses a redundant notice.
Recovery notices contain neither stack traces nor provider error details.

The notice does **not** retry the request, reset the conversation, or claim that
the agent has recovered. A maintainer should:

1. Inspect execution health and runner logs; restore the LLM service or credentials
   if that is the cause.
2. Stop the repository with `sciencehands stop --repo OWNER/REPO`, keeping the
   daemon running until it confirms the sessions have stopped.
3. Retire the unhealthy Co-Advisor conversation with
   `sciencehands reset-conversation --repo OWNER/REPO --coadvisor`.
4. Run `sciencehands resume --repo OWNER/REPO`, verify the fresh conversation
   makes progress, and ask the user to submit the request again.

Use the same deployment environment/settings file for these commands. The
repository-level stop/resume affects its other agents too; the reset itself
targets only the Co-Advisor and retains the old conversation history.

## Role config and profiles

Role configs live under `sciencehands/agents/config/<role>/default.yaml`.

| Role | Config path | Default profile MCP servers |
|---|---|---|
| `coadvisor` | `sciencehands/agents/config/coadvisor/default.yaml` | `coadvisor_delegation` |
| `cosolver` | `sciencehands/agents/config/cosolver/default.yaml` or active team role config | `cosolver` by default; team and profile configs may add ODR or other servers |
| `swe-agent` | `sciencehands/agents/config/swe-agent/default.yaml` | `github_research` |

Profile highlights:

- `default` vs `default_no_docker`: same logical tool set, different MCP launch commands.
- Team role configs can add named cosolver sub-agents without replacing the built-in `default.yaml`.
- Delegated sub-agents declare their own MCP mappings; they do not inherit the top-level role's servers.

### Daemon settings sourced from role config

Some daemon behavior is read from top-level keys in the main role's config YAML, loaded and validated at startup by `sciencehands/app/role_config.py`:

| Key | Role | Effect |
|---|---|---|
| `max_cosolvers` | main role (e.g. `coadvisor`) | Per-repo cap on live cosolver sessions. **Required**; loading raises `SystemExit` if missing, non-integer, or `< 1`. There is no CLI flag or env-var fallback. |
| `max_swe_agents` | main role (e.g. `coadvisor`) | Per-repo cap on live ephemeral swe-agent sessions. **Optional** (default `4`); `0` disables `delegate_to_swe_agent`. A present non-integer or negative value raises `SystemExit`. |
| `enable_team_management` | `coadvisor` profile | Enables the coadvisor's team-management tools and the `discussion_comment` / `team_heartbeat` triggers. Also installs the team-roster GitHub Action into the repo at daemon launch (host-side via `sciencehands/app/team_setup.py`; opens a PR). The repo must have GitHub Discussions turned on (Settings → General → Features), since the roster lives in a pinned discussion: the daemon will not start without them. |
| `time_to_first_heartbeat_minutes` | `coadvisor` | Delay from daemon start to the first `team_heartbeat`. |
| `heartbeat_mode` / `heartbeat_static_interval_hours` | `coadvisor` | `dynamic` (default; coadvisor paces the cadence) or `static` (daemon uses the fixed `heartbeat_static_interval_hours`). |
| `heartbeat_interval_{min,max,step}_hours` | `coadvisor` | Dynamic-mode grid the coadvisor's chosen next-heartbeat delay is snapped to (default `[0.5, 6.0]` in `0.5`h steps). Validated: `min > 0`, `max >= min`, `0 < step <= (max - min)`. |
| `heartbeat_body_template` | `coadvisor` | Packaged heartbeat prompt; defaults to `team_management_heartbeat.j2`. |
| `autonomous_mode` | `coadvisor` | When `true`, the coadvisor's initial trigger (if a `discussion_comment`) gets `prompts/coadvisor/team_trigger.txt` appended. Default `false`. |

## GitHub authentication model

ScienceHands authenticates to GitHub with **two distinct identities**, by design:

| Identity | Used by | Branch protection |
|---|---|---|
| **`sciencehands-app` GitHub App** (installation token, `GH_TOKEN`) | The daemon and all agent sessions (coadvisor/cosolver): polling, posting issue/PR comments, branching, and opening PRs. Acts as `sciencehands-app[bot]`. | **Gated.** Stays subject to the default branch's protection rules, so essentially all agent work lands through reviewed pull requests — never a direct push to `main`. |
| **"ScienceHands Team Renderer" GitHub App** | Only the team-roster GitHub Action (`render_team.yaml`) when it commits generated files back to a protected default branch. | **Bypass.** This dedicated App is added to the branch ruleset's bypass list so the mechanical render can push directly. |

To deploy ScienceHands, register your own App (or join your team's): see
[Bring your own GitHub App](github-app.md), which also lists the permissions it needs.

**Least privilege.** `sciencehands-app` should hold exactly the six repository permissions in
that list (Metadata read; Contents, Issues, Pull requests, Discussions and Workflows write) and
no webhook events. The operations that need more (ruleset bypass, deleting issues, clearing
workflow runs) use an operator-held admin token instead. `sciencehands github-app check
--repo OWNER/REPO` compares the App, and that repository's installation, with the list and
links the settings page to fix it.

A personal access token is **not** supported: the agents would act as that person, under
their name. Without App settings the daemon, `init`, `doctor` and `reset-repo` stop with
instructions (`sciencehands github-app join` or `create`).

### Credentials and the private key

The **Client ID and app slug are shared** across ScienceHands developers; the **private key
is per-developer**. Any key mints tokens for the same `sciencehands-app[bot]` — keys are an
operational control, not an identity, so each developer generating their own means one can
be revoked (offboarding, lost laptop) without disrupting the rest. Generate one under the
App's **General → Private keys → Generate a private key**; the `.pem` downloads once.

Keep it out of the repo, `chmod 600`, and configure it in the **daemon's host environment**
(your settings file via `sciencehands init`, or your shell) — **never in `secrets.env`**, which is bind-mounted
into every agent container. See [README Step 2](https://github.com/NLR-Theseus/sciencehands/blob/main/README.md#step-2-github-authentication)
for the walkthrough.

| Variable | |
|---|---|
| `SCIENCEHANDS_GH_APP_CLIENT_ID` | Shared Client ID (or numeric App ID). |
| `SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH` | Path to your `.pem`. |
| `SCIENCEHANDS_APP_SLUG` | `sciencehands-app`. **Required** — installation tokens cannot call `/user`, so without it `get_self_login()` returns `""`, self-comment filtering silently disables, and the daemon answers its own comments. |
| `SCIENCEHANDS_GH_APP_INSTALLATION_ID` | Optional; auto-resolved from the repo. |
| `SCIENCEHANDS_AUTH_DIR` | Host dir the rotating token is published to (default `~/.sciencehands_auth`). |

Verify a key without launching the daemon: `python scripts/gh_app_token.py --repo OWNER/REPO`.

### Token rotation

```
private key (.pem) ──sign──▶ JWT (≤10 min, app-level endpoints only)
                              └─▶ installation token "ghs_…" (1 hour)  ← this is GH_TOKEN
```

`app.py::setup_github_auth` mints the first token and returns an
`InstallationTokenManager`; the poll loop calls `current()` each tick, which re-mints ~10
min before expiry. Every token — the first and each rotation — is published to `os.environ`
and written to `$SCIENCEHANDS_AUTH_DIR/gh_token`. `base_runner` bind-mounts that
**directory** read-only into each agent container, and every consumer re-reads it at point
of use, which is what lets an hour-old session keep working:

| Consumer | How it stays fresh |
|---|---|
| MCP tools (comments, PRs) | `load_github_token()` checks the token file *before* env |
| `git push` | credential helper `cat`s the file per invocation |
| `gh` CLI | `gh()` passes the resolved token to the subprocess |
| terminal shell | `.bashrc` re-exports it on every `bash -lc` |

Two details are load-bearing:

- **The file wins over env vars.** Env is a snapshot taken at container start; the token
  expires an hour later, so anything reading env alone goes stale mid-session.
- **The directory is mounted, not the file.** Publishing is an atomic rename, which swaps
  the inode — a file-level bind mount pins the original inode and agents would read the
  first token forever.

### Why a separate renderer App

The renderer App exists for one narrow reason: when `enable_team_management` is on, the `render_team.yaml` workflow regenerates `TEAM.md`, `team.json`, `team_plan.md`, and the pinned-discussion state and must commit them back to the default branch. We want to keep the default branch protected (PR-required) for the agent account, so the App provides a separate, auditable identity that is allowed to bypass that one rule for these generated files. It is **not** the agent account and is not used for any agent activity. Team management requires it: with `enable_team_management` on, the daemon will not start without `SCIENCEHANDS_TEAM_RENDER_APP_ID`, and the workflow fails without the App's secrets.

### Maintaining scaffold formatting

Keep the shipped team helpers and workflow clean before they are copied into
target repositories. From the ScienceHands checkout, apply safe Python fixes and
formatting with:

```bash
uvx ruff check --fix sciencehands/team/scaffold/scripts
uvx ruff format sciencehands/team/scaffold/scripts
```

The team tests check shipped assets for trailing whitespace and a single terminal
newline, and check generated roster Markdown through the sync/render pipeline.
Run them with `python -m pytest tests/team -q`. These checks cover common formatting
failures, not every target repository's custom lint or type-checking policy.
They do not change target-repository CI configuration or execute its hooks.

### Creating the renderer App

Run this once when you set up team management. GitHub has no API for creating or installing an App, so it opens two pages for you to click through and does the rest:

```bash
sciencehands github-app create --renderer --repo OWNER/REPO
```

1. It opens the prefilled App page (Contents and Discussions read/write, no webhook). Click **Create GitHub App**. The key is saved next to your settings file (mode 600), and `SCIENCEHANDS_TEAM_RENDER_APP_ID` is written there.
2. It opens the install page and waits. Install the App on the repos that use team management.
3. With your `gh` login, it stores `TEAM_RENDER_APP_ID` and `TEAM_RENDER_APP_PRIVATE_KEY` as Actions secrets:
   - For an organization's repos, once at org level, shared with the repos given with `--repo` (or the ones the App was installed on).
   - For a personal account's repos, on each repo, since personal accounts have no org secrets.
4. It adds the App to the bypass list of every ruleset on those repos that requires pull requests.

The App is created under the owner of the `--repo` repos, because a private App can only be installed on the account that owns it. Pass `--org ORG` instead of `--repo` to create it for an organization without naming repos; the secrets are then shared with the repos you install it on. Add `--host` for GitHub Enterprise Server.

Steps 3 and 4 need admin on the org or repos. When they fail, the command prints what to run by hand:

```bash
gh secret set TEAM_RENDER_APP_ID --repo OWNER/REPO --body APP_ID
gh secret set TEAM_RENDER_APP_PRIVATE_KEY --repo OWNER/REPO < renderer.private-key.pem
```

(`--org ORG --visibility selected --repos NAME` instead of `--repo` for org secrets.) For a repo you add later, install the App on it and give it the secrets the same way. Rulesets on private repos owned by a personal account need GitHub Pro or a paid plan.

### How the renderer App is wired

- **Credentials are two Actions secrets**, `TEAM_RENDER_APP_ID` and `TEAM_RENDER_APP_PRIVATE_KEY`. The workflow reads them as `secrets.*`, which finds repository and organization secrets alike. When either is missing, the workflow stops with an error that names the command above.
- The workflow mints a short-lived installation token from those secrets with `actions/create-github-app-token@v1`, and uses it for both pushes of generated files and the discussion update. `actions/checkout` runs with `persist-credentials: false` so the default `GITHUB_TOKEN` credential cannot override the App token in the push URL (otherwise the push would authenticate as `github-actions[bot]`, which is **not** on the bypass list, and be rejected). The job's own `GITHUB_TOKEN` only checks out the repo and reads issues.
- **Discussion sync.** The pinned "Team Roster and Discussion" thread is read and updated through the GraphQL Discussions API with the App's token, so it is authored by the App. With `discussions: write`, an installation token can read `discussionCategories` and run `createDiscussion`, `updateDiscussion` and `addDiscussionComment` (verified 2026-08-28). The App-level grant is not enough on its own: the **installation** must also accept the permission, or the step fails on `discussionCategories`.

### Ruleset bypass automation

When the daemon launches against a team-management-enabled repo, it adds the App to the bypass list (`sciencehands/app/team_protection.py::ensure_team_render_bypass`, invoked from `app.py` right after `initialize_team_on_repo`). `github-app create --renderer` runs the same code. It is conservative and idempotent: it only *appends* the App to the `bypass_actors` of existing branch rulesets that require pull requests — it never creates or removes rules and never touches other bypass actors. It no-ops (with a clear, actionable log, never raising) when the token lacks admin, the ruleset is org-inherited, or no PR-requiring ruleset exists.

**Writing a ruleset bypass requires repo `Admin`.** Scopes are not enough — the token's *account* must have the Admin role on the repo (a `repo`-scoped PAT owned by a write-only collaborator still gets `404` on the ruleset write). Because the agent-shared `GH_TOKEN` should stay non-admin, set a **dedicated admin provisioning token** in `SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN`; the daemon uses it *only* for this bypass write and never injects it into agent containers. Keep it in the daemon's **host environment** (your settings file or shell — see [Settings](#settings-and-sciencehands-start)) — **not `secrets.env`**, which is bind-mounted into every agent container. When unset, the bypass write uses `GH_TOKEN`.

If no admin token is available, add the renderer App to the bypass list **once, by hand**:

1. Open the repo's **Settings → Rules → Rulesets** and click the ruleset that requires pull requests on the default branch.
2. Under **Bypass list**, click **Add bypass** and pick the renderer App. It is listed only once the App is installed on the repo.
3. Leave its mode as **Always allow** (not *For pull requests only*: the workflow pushes directly) and click **Save changes**.

Once present, the entry persists and the daemon detects it and no-ops. The automation and these steps cover rulesets only. A branch protected by a classic branch-protection rule has no bypass list an App can join on a personal account, so protect it with a ruleset instead. **Org-level rulesets** can't be edited through the repo API at all — add the App to the bypass in the *organization* ruleset settings once, and every repo inherits it.

## Communication in base_runner.py

`base_runner.py` treats communication as a first-class mode.

### 1) Initial trigger execution

At startup, `run_agent_session(...)` loads the initial trigger, fetches live issue-thread context when an issue number is available, builds a full prompt, and runs one conversation turn.

- Prompt construction uses trigger metadata plus current issue context.
- Main-role sessions are explicitly instructed in-prompt to post final responses to the originating GitHub thread.

### 2) Continuous loop behavior

The runner loop for each long-lived agent performs three operations repeatedly:

1. Container outbox to host outbox bridge
    - Reads `/workspace/outbox/*.json` in container
    - Copies actions to host session `outbox/`
    - Deletes copied files from container

2. Inbox trigger processing
    - Reads new `inbox/trigger_*.json`
    - Rebuilds issue-thread context
    - Builds a follow-up message and sends it with `conversation.send_message()`
    - Processes trigger files sequentially in arrival order

3. Token-usage snapshotting
    - Periodically reads cumulative conversation statistics.
    - Writes a complete, atomically replaced `usage.json` snapshot after usage is
      available. The snapshot contains combined prompt, completion, cache-read,
      cache-write, reasoning, and cost totals, plus a per-LLM breakdown.

### 3) Steering and message injection

`conversation.run()` runs in a background thread managed by `_ConversationRunner`.
When a new inbox trigger arrives, the runner sends its follow-up message directly
to the existing conversation. If the conversation is still running, OpenHands
queues the message and the current loop picks it up without restarting the run;
when the run has stopped, the runner starts a new conversation thread.

The coadvisor is intentionally serialized: if it is mid-turn, the runner waits
for that turn to finish before sending the next message so its conversation state
is settled before coordination work continues. Cosolvers can receive injected
messages during an active turn. SWE-agent sessions are one-shot and do not watch
an inbox after their delegated task starts.

The daemon side remains file-based: `app.py` and `SessionManager` write incoming
triggers to the session inbox, while `base_runner.py` owns delivery into the
OpenHands conversation. App-level routing and runner-level steering are separate
concerns.

### 4) Status updates

Runner writes `status.json` across lifecycle transitions (`starting`, `running`, `idle`, `stopped`) while processing initial and inbox-trigger work.

Outbox `update_status` actions are executed by the app daemon via `actions.py` (not by the runner loop itself).

## Token usage and cost tracking

Cost tracking is best-effort observability and does not control agent execution.

### Open Deep Research usage

ODR's `conduct_deep_research` MCP response supplies provider-reported token counts
in `structuredContent.usage`, alongside the unchanged report text. ScienceHands
preserves that structured response in an `ODRToolObservation` and records its
per-model usage in native OpenHands conversation statistics under
`odr:<conversation id>:<model>` usage IDs. These rows flow through the same
`usage.json` snapshots, restart banking, and Identity cost-tracker aggregation as
the main agent and condenser. Host agents and the container agent server install
the same adapter patch; rebuild the agent-server image after updating it.

Each tool result has a persisted accounting ID. Reprocessing an observation or
polling a snapshot does not add it again; a new research call counts as new usage.
Failed research still contributes usage reported before the failure. Delegated
subagents' ODR rows are copied to the parent after delegation returns, replacing
their cumulative rows rather than adding them again. Counts are unavailable
until the ODR call returns; a timeout that delivers no response cannot be
accounted for. Search/API fees outside LLM token usage are not included.

Token fields are prompt/input, completion/output, cache-read, cache-write, and
reasoning. ODR reports cache counts as subsets of prompt tokens and reasoning
as a subset of completion tokens; neither is added again to the totals.
ScienceHands validates the counts and per-model totals before recording them.
Missing or invalid usage is logged, and accounting warnings are retained in the
observation without replacing a successful report with an error.

USD cost is an **estimate** computed with the installed LiteLLM pricing catalog
(the SDK's calculator), or a matching registered LLM's explicit input/output
rates. Only known transport prefixes are removed for lookup; model aliases are
not guessed. Unknown pricing retains the tokens, logs a warning, and leaves
that model's cost unpriced rather than inventing a rate. Provider discounts,
per-request context tiers, and proxy markups may differ from this estimate,
because ODR supplies aggregate token counts, not billing receipts. ODR's
`llm_calls_without_usage` also produces a warning when accounting is incomplete.

This requires the ODR producer changes in
[NLR-Theseus/open-deep-research#4](https://github.com/NLR-Theseus/open-deep-research/pull/4);
the submodule tracks `main` and is pinned to a commit containing that merged PR. Older ODR servers
still return their reports but log a missing-usage warning.

Run the live Docker accounting probe from the checkout root with a running host
LiteLLM proxy and `LLM_API_KEY` in the environment or checkout `secrets.env`:

```bash
docker build -f docker/Dockerfile -t sciencehands-odr-cost-accounting:live .
SCIENCEHANDS_AGENT_SERVER_IMAGE=sciencehands-odr-cost-accounting:live \
  .venv/bin/python tests/agents/odr_mcp_tool_integration.py
```

The probe makes a bounded real ODR call using `gpt-5-mini` by default (`--llm`
overrides it), with web search disabled. It verifies structured usage, exact
per-model token counts, positive estimated costs, saved conversation metrics,
and runner snapshots without double counting. Evidence is written under
`logs/odr-live-*`; `--dry-run` creates the Docker conversation without model calls.
The image includes the checked-out ODR submodule, so rebuild after updating it.

### Session snapshots

The runner logs cumulative usage from the OpenHands conversation and persists it
to `<session workspace>/usage.json` roughly every 40 seconds while the session is
active. Snapshots include combined totals and, when more than one LLM is in use,
separate rows for each usage id (for example the main agent and the condenser).
Zero-usage snapshots are skipped until an LLM completion exists.

The daemon prints a cross-session usage table roughly every 60 seconds. It reads
the latest snapshot for every active session, reports prompt/completion/cache/
reasoning tokens and cost, shows snapshot age, marks snapshots older than five
minutes as stale, and prints per-LLM details when available. Missing snapshots
are reported as "no LLM completion yet" rather than treated as zero spend.

Before `SessionManager` restarts a session and clears its workspace snapshot, it
banks the previous combined totals in the session registry. The cost tracker adds
those banked totals to the current `usage.json`, so stable cosolver session ids
retain cumulative history across daemon or runner restarts. It aggregates all
sessions for the repository, including stopped and crashed sessions, into
cosolver Identity buckets; coadvisor and SWE-agent spend share the Co-Advisor
bucket.

When team management is enabled, each coadvisor heartbeat recomputes these
totals and creates or updates one marked cost-tracker comment on the pinned
`Team Roster and Discussion` thread. The comment is deterministic and daemon-
generated, not produced by the coadvisor LLM, and is refreshed on the heartbeat
cadence rather than on a separate cost-tracker poll.

## Outbox action protocol

Communication tools in `sciencehands/tools/communication.py` write action files to `/workspace/outbox`. The daemon scans host outboxes each poll cycle and executes actions through `actions.py`.

| Action | Produced by | Daemon effect |
|---|---|---|
| `launch_cosolver` | Coadvisor `async_delegate_tool` | Creates/routes a synthetic `cosolver_task` trigger and starts or reuses cosolver session |
| `launch_swe_agent` | Coadvisor `delegate_to_swe_agent` | Creates a synthetic `swe_agent_task` trigger and starts a fresh ephemeral swe-agent session (subject to `max_swe_agents`) |
| `schedule_next_heartbeat` | Coadvisor `schedule_next_heartbeat` | Sets the delay to the next `team_heartbeat`, snapped onto the configured grid |
| `message_coadvisor` | Cosolver `message_coadvisor` | Sends notification trigger to coadvisor session |
| `message_cosolver` | Coadvisor message tool | Sends a notification trigger to the cosolver owning the target Issue |
| `update_status` | `async_waiting_for_input` | Updates recorded session status (for example `waiting`) -- not used currently |
| GitHub comment (direct) | `post_issue_PR_comment` | Posts comment directly via GitHub helper (no outbox action dispatch step) |

## Settings and `sciencehands start`

`sciencehands start` replaces `scripts/run_app.sh`, which is now a one-line shim. The
settings the script hardcoded — and that people typed their credentials into, in a tracked
file — are declared once in `sciencehands/settings.py` and read from settings files outside
the repo.

```bash
sciencehands help          # the same text as -h; `help <command>` explains one command
sciencehands init          # asks for credentials + LLM endpoint, writes the user file, checks it
sciencehands doctor --repo OWNER/REPO  # checks settings, GitHub, Team Renderer App id, image, LLM, MCP servers
sciencehands config show   # every setting, its value (secrets masked), and where it came from
sciencehands config set KEY VALUE  # save one setting to your settings file; `config unset KEY` removes it
sciencehands start --repo OWNER/REPO [--with-simulated-research-advisor] [--enable-otel] [daemon flags…]
```

Where a value comes from, highest precedence first:

| | Source | |
|---|---|---|
| 1 | Your shell | Anything already exported. |
| 2 | `--env-file PATH` | Accepted before or after any subcommand. |
| 3 | `~/.config/sciencehands/.env` | Honors `$XDG_CONFIG_HOME`. Written by `sciencehands init`. |
| 4 | `secrets.env` at the repo root | **Agent-safe settings only** (`GH_TOKEN`, `LLM_*`, …). Written by `sciencehands init`; see *Two files, one set of answers*. |
| 5 | Defaults in `settings.py` | What `run_app.sh` used to hardcode. |

- Files are `KEY=value` lines; `export KEY=value` works too, so a file written for `source`
  needs no changes. Paths expand `~` and `$VAR`.
- **An empty value means unset** at every layer, as `${VAR:-default}` treats it — a copied
  template full of `KEY=` lines does not blank out the defaults.
- `GH_TOKEN` falls back to `GITHUB_TOKEN` (what `secrets_create.sh` writes) only when
  `GH_TOKEN` is unset everywhere. `start` then sets `GITHUB_TOKEN` to the chosen token, so a
  stale one left in the shell cannot outrank it — `load_github_token` prefers `GITHUB_TOKEN`.
- **Host-only secrets** (`SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH`,
  `SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN`, `HUMAN_ADVISOR_GH_TOKEN`) are *not applied*
  from `secrets.env`, which is bind-mounted into every agent container; `start` and
  `config show` warn when they find one there.
- Every other `sciencehands` command reads the same files, so `status`, `pause`, and
  `reset-repo` look in the registry and control dir the daemon was started with.

**Which model.** `LLM_MODEL` is the one setting with no hardcoded fallback. Everyone edits
their own `litellm/config.yaml`, so a model named here would be one somebody's proxy does
not serve — and that surfaces as `ProxyModelNotFoundError: Invalid model name passed in`
deep inside an agent run. Instead:

- Unset, it becomes the **first `model_name` in the LiteLLM proxy config**, and
  `config show` names that file as the source. `start` prints the model it resolved.
- Set to `litellm_proxy/<name>` the config does not serve, `start` refuses and lists the
  names it does serve — before any agent starts.
- Set to something that does not go through the proxy (`anthropic/…`), it is left alone.
- With no readable config, an unset model is an error saying what to set, and a set one
  gets a warning that it could not be checked.
- `SCIENCEHANDS_LITELLM_CONFIG` points at a proxy config outside this checkout; it is read
  straight from the settings layers, since resolving `LLM_MODEL` depends on it.

**Two files, one set of answers.** There are two files because they have two jobs, but you
fill in neither by hand: `sciencehands init` asks once and writes both.

- The **host settings file** (`~/.config/sciencehands/.env`) is what the daemon reads.
  The wizard offers an optional agent-server image override here; Enter keeps the
  resolved default without pinning it.
- **`secrets.env`** at the repo root is bind-mounted into every agent container, and
  `base_runner` copies it unconditionally — so a run cannot start without it. `init` writes
  the settings marked `agent` in `settings.py` (`GH_TOKEN`, `LLM_MODEL`, `LLM_API_KEY`,
  `LLM_BASE_URL`) there, because `forward_env` does not carry them into the container.
  Everything else already in the file — AWS credentials, `TAVILY_API_KEY`, whatever
  `secrets_create.sh` wrote — is left untouched.
- The wizard also offers an optional `SFAPI_KEY_PATH` for HPC credentials, suggesting
  `~/.superfacility`. The directory should contain `clientid.txt` and `priv_key.pem`;
  enable it only when the path exists. It is written to `secrets.env` and mounted
  into agents. The wizard also offers optional Slurm defaults; the SFAPI backend and
  Perlmutter system are the defaults,
  with `debug` partition and `gpu` constraint suggested for new SFAPI setups.
  See [HPC setup](tools.md#setup-and-auth).
- Values you accepted by pressing Enter are written out too: the container cannot see a
  host-side default or the first model in your proxy config, only what is in the file.
- **`init` removes `GH_TOKEN`/`GITHUB_TOKEN` from `secrets.env`** (it shows the removal
  before writing). The daemon mints the App's installation token hourly and hands it to
  agents, so a token left there from an old personal-token setup could otherwise become the
  identity agents act as.
- Host-only secrets are never written there, and one found there is reported, not applied.

**Before launching**, `start` checks the GitHub App settings (Client ID, a key file that
exists, and the app slug), key- and settings-file permissions, that
`secrets.env` exists at all, and then tmux and Docker. Settings errors on a terminal offer to
run `sciencehands init`.

**How settings reach runners.** Runners run under tmux, and tmux starts a new session with
the environment of the tmux *server* — which, if you already had tmux open, never saw the
daemon's variables. So each setting a runner reads is marked in `settings.py` and written
into that session's `launch.sh` (mode 700) explicitly. Until this, `MCP_TOOL_TIMEOUT_SECONDS`,
`SCIENCEHANDS_CONTROL_DIR`, `SCIENCEHANDS_PERSIST_CONVERSATIONS`, and the advisor's
`HUMAN_ADVISOR_GH_TOKEN` reached runners only when the daemon happened to start the tmux
server itself. `HUMAN_ADVISOR_GH_TOKEN` is written only into the advisor's own launcher.

| `start` flag | Anything else goes to the daemon |
|---|---|
| `--with-simulated-research-advisor` | Also run the advisor daemon (own state file, `--tag alex`, log at `~/.sciencehands_simulated_research_advisor.log`), stopped when the main daemon exits. |
| `--advisor-role-config FILE` | The advisor's config under `agents/config/simulated_research_advisor/`. Default `level1_auto_approve.yaml`. |
| `--enable-otel` | Export traces. Requires `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` (there is no hardcoded LAN IP any more); fills in protocol `http/protobuf` and service name `openhands` when unset. `OTEL_*` values in a settings file are passed through with or without the flag. |
| `--env-file PATH` | See the precedence table. |

`sciencehands help` prints the same text as `-h`, and `sciencehands help <command>` prints
one command's options.

**Behavior changes from `run_app.sh`.** Values exported in your shell now win: the script
overwrote `LLM_MODEL`, `SCIENCEHANDS_AGENT_SERVER_IMAGE`, `SCIENCEHANDS_AGENT_SERVER_PORT`,
`SCIENCEHANDS_TEAM_RENDER_APP_ID`, `SCIENCEHANDS_RUN_ROOT`, and
`SCIENCEHANDS_SESSION_REGISTRY` regardless of what you had set. `--enable-otel` no longer
requires `LANGSMITH_API_KEY`, which nothing on the host read.

## Required environment variables

The complete list, with defaults and which of them reach runners, is `sciencehands/settings.py`;
`sciencehands config show` prints it with current values. The ones most often set:

| Variable | Meaning |
|---|---|
| `SCIENCEHANDS_GITHUB_HOST` | Which GitHub to talk to. `github.com` by default; set a GitHub Enterprise Server host (e.g. `github.nlr.gov`) or a `<tenant>.ghe.com` tenant and the REST/GraphQL endpoints, clone URLs, comment links and the `gh` CLI (`GH_HOST` plus `GH_ENTERPRISE_TOKEN` inside agent containers) all follow. `GH_HOST` alone is honored as a fallback; `GITHUB_API_BASE` still overrides the derived REST base for an unconventional API path. |
| `SCIENCEHANDS_TEAM_RUNS_ON` | `runs-on` label written into the team-render workflow when the daemon installs it into a repo. `ubuntu-latest` by default. GitHub Enterprise Server has no hosted runners, so set your runner or scale-set label there (e.g. `theseus-runners`, or `[self-hosted, linux]`). Applies at install time; an already-installed workflow keeps its label. |
| `GH_TOKEN` | Set internally: the App's current installation token, which the daemon mints and hands to runners and agents. Not a setting to fill in; personal access tokens are not supported. See *GitHub authentication model*. |
| `SCIENCEHANDS_GH_APP_*`, `SCIENCEHANDS_APP_SLUG`, `SCIENCEHANDS_AUTH_DIR` | GitHub App auth: Client ID, private key, app slug, and the host dir the rotating token is published to. Set in the **host env** (a settings file — `sciencehands init`), never `secrets.env`. See *GitHub authentication model*. |
| `LLM_MODEL` | LiteLLM/OpenHands model identifier. Defaults to the first model your LiteLLM proxy config serves (see *Which model* above) — no model is hardcoded. Role profiles, Identity Classes, and delegated-subagent entries may override it with `model`; condensers may independently use `condenser_model`. Completion length follows the same precedence via `max_output_tokens` (agent, inherited by the condenser) and `condenser_max_output_tokens` (condenser only). |
| `LLM_API_KEY` | LiteLLM API key |
| `LLM_BASE_URL` | LiteLLM proxy URL |
| `SCIENCEHANDS_AGENT_SERVER_IMAGE` | Agent server image used by session workspaces |
| `SCIENCEHANDS_AGENT_SERVER_PORT` | Base port for runner workspace server |
| `SCIENCEHANDS_RUN_ROOT` | Root directory for session files. Read in one place (`session_manager.run_root`) so session creation, `--clear-sessions`, and leaked-container discovery cannot disagree about where sessions live. |
| `SCIENCEHANDS_SESSION_REGISTRY` | Session registry JSON path; defaults to `<run root>/repos/OWNER__REPO/sessions.json`, one per repository. Setting it puts every repository in this one file. |
| `STATE_PATH` | Daemon poller state JSON path; defaults to a separate file under `<run root>/repos/OWNER__REPO/` for each role. Overridden by `--state`. |
| `SCIENCEHANDS_RUNNER_SCRIPT` | Runner entry point path (typically `sciencehands/app/base_runner.py`) |
| `SCIENCEHANDS_TEAM_RENDER_APP_ID` | App id of the Team Renderer App, written by `sciencehands github-app create --renderer` or `sciencehands github-app join`. No default. Required when team management is on: the daemon will not start without it. At init the daemon adds the App to the branch-ruleset bypass (given an admin token) so the team-render workflow can push generated files to a protected default branch. See [Creating the renderer App](#creating-the-renderer-app). |
| `SCIENCEHANDS_TRIGGER_MIN_ASSOCIATION` | Who can trigger agents: `OWNER`, `MEMBER`, `COLLABORATOR`, `CONTRIBUTOR` (default) or `NONE`. At least `COLLABORATOR` on a public repo. See *Who can trigger agents*. |
| `SCIENCEHANDS_TRIGGER_RATE_LIMIT` | Most triggers one GitHub user can send per minute (default 5; `0` is off). See *Rate limit per user*. |
| `SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN` | Dedicated **admin-scoped** token used *only* for the ruleset-bypass write at init (so the agent-shared `GH_TOKEN` can stay non-admin). Set it in the host env (a settings file or your shell) — **never** in `secrets.env` (mounted into containers). Falls back to `GH_TOKEN` when unset. Optional. |

## Important CLI options

| Flag | Meaning | Default |  
|---|---| --|
| `--repo OWNER/REPO` | Repo to monitor (auto-inferred from git remote if omitted) | |
| `--agent-role` | Top-level role for poller routing | `coadvisor` |
| `--agent-role-config` | Role config YAML filename under the selected role | `default.yaml` |
| `--execution-environment` | Profile name from the selected role YAML | `default` |
| `--runner-script` | Script launched in tmux per session | `sciencehands/app/base_runner.py` |
| `--interval` | Polling interval seconds | 10  
| `--mention` | Mention token trigger | `@sciencehands` |
| `--clear-sessions` | Stop sessions (containers first) and clear registry/run artifacts/state | |
| `--dry-run` | Poll and route without launching/acting | |
