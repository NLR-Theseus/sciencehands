# Agent runner status transitions

The host runner in [base_runner.py](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/base_runner.py) writes
`<workspace_dir>/status.json` as `{"status": "...", "detail": "...", "ts": ...}`.
The daemon owns a separate `AgentSession.status` registry entry in
[session_manager.py](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/session_manager.py). Runner values are
`starting`, `running`, `idle`, `paused`, `stopped`, and `crashed`. The registry
enum also defines `waiting`, which the runner never writes. Neither status is
an atomic snapshot of the other process, conversation, or file queues.

Here **session** means the registry entry, **runner** the host process in tmux,
**conversation** the remote OpenHands conversation and its background
`conversation.run()` thread, **inbox** the host `inbox/trigger_*.json`, and
**outbox** both container `/workspace/outbox/*.json` and host
`outbox/action_*.json`. The daemon scans host outboxes only for active registry
sessions. Unless stated otherwise, a status write does not change the
registry, empty the inbox, or flush the outbox. The entries below specify the
last *written* file status, not every instantaneous conversation state.

## Role config selection on launch and resume

The daemon passes its explicit `--agent-role-config` only to its main session,
including when that main role is a cosolver. Delegated cosolver and SWE-agent
commands omit this flag on initial launch, trigger dispatch, and operator resume.
Their runner resolves the config from `_active_team.json` when the manifest's
role matches, otherwise from the role's shipped default. The registry's
`role_config` field is not used by the command builder to select a delegate's
config.

Resume rebuilds the launcher rather than reusing its previous command. It
resolves the currently installed team config again; it does not pin the original
filename. If the resulting agent spec differs from the saved conversation, the
conversation-spec guard still refuses to resume rather than silently switching
agents.

## Runner and manager writes

| From -> to | Preconditions (session, runner, conversation, inbox/outbox) | Postconditions (session, runner, conversation, inbox/outbox) |
| --- | --- | --- |
| No file -> `starting` | Daemon launched a runner with an initial trigger and usually registered `STARTING`; runner created the host inbox. No new conversation turn has started. | Runner writes `fetching issue context`; registry may already be promoted to `RUNNING` by tmux reconciliation. Inbox is not drained and the outbox bridge has not run. |
| `starting` -> `starting` | Initial prompt and fetched issue context (or fetch-error text) are ready; no conversation thread is running. | Runner writes `launching OpenHands workspace`, then probes the LLM, sets up persistence and launches Docker. Registry and queues are unchanged by the write. |
| `starting` -> `crashed` | LLM preflight probe raises after the second `starting` write. | Runner writes `crashed` and raises without starting a conversation. Reconciliation later marks the session `CRASHED` if still active. Inbox was not delivered; no outbox bridge ran. Other setup failures can leave `starting`, or no file if they occur before the first write. |
| `starting` -> `running` | Workspace and conversation exist; initial prompt is built. | Runner writes `processing <trigger kind>` **before** sending the prompt and starting a thread; this status does not prove the turn has begun. Registry may still be `STARTING`; host outbox exists but no bridge has run; initial trigger is not an inbox file. |
| `running` -> `crashed` | Initial `ensure_running()` raises after `conversation.send_message(prompt)`. | Runner writes `initial trigger failed`, raises and leaves the workspace scope. Registry becomes `CRASHED` only on reconciliation; the turn may have failed or partially run; no inbox consumption or outbox flush is promised. A later background-thread failure does **not** use this transition. |
| `running` -> `idle` | `_record_thread_completion()` observes the initial or injected thread already dead, or an inbox-loop pass samples its alive-to-dead edge. | Runner stays alive (except on the one-shot path); conversation remains available but its thread has ended, possibly with an unreported exception. Registry generally stays `RUNNING`. Inbox and both outboxes may still contain pending files. Immediate completion logs usage; a later loop observation only changes status. |
| `idle` or `running` -> `running` | Unheld runner finds a parseable, unseen inbox trigger. A cosolver can inject while a prior thread is live; coadvisor and simulated research advisor wait for it to end first. | Runner writes `processing <trigger kind>` before fetching context, sending the message and calling `ensure_running()`. On success it marks the filename processed and attempts deletion; the conversation either queues the message in its live thread or starts a new thread. On failure the file may remain, but its key was already marked seen, so a later pass can skip/delete it. Outbox bridging happens earlier in the unheld pass. |
| `running` or `idle` -> `paused` | Long-lived runner observes non-`RUNNING` control and local `held` is false. | Runner sets `held`, calls `conversation.pause()` (effective between steps), then writes `paused`; an active step can still finish. Subsequent held passes check for thread errors but skip inbox and container-outbox processing, leaving files pending. Daemon separately marks registry `PAUSED` for soft hold; hard-stop control may instead kill the runner. |
| `paused` -> `running` | Held runner sees `RUNNING` control. | Runner clears `held`, writes `resumed`, then calls `ensure_running()` and resumes inbox/outbox passes. A live thread continues or a dead thread can restart; `running` alone does not guarantee active work. Daemon separately promotes registry `PAUSED` to `RUNNING`; pending files drain on later passes. |
| `idle` or `running` -> `running` (loop error) | Exception escapes an unheld loop pass, including a surfaced background conversation error. | Runner logs the traceback, rewrites `running` with an error detail, sleeps and retries; registry does not become `CRASHED`. Conversation may be alive or dead and queues may be partly processed. A cosolver thread error can also produce a best-effort coadvisor action in the host outbox. |
| `paused` -> `paused` (loop error) | An exception escapes a held pass. | Runner rewrites `paused` with error detail and retries; conversation and queues are not reset. |
| `running` -> `stopped` (one-shot) | SWE-agent's initial conversation thread has joined successfully. | Runner writes `stopped` but then calls the shared completion check below; it never watches the inbox or bridges the container outbox. Registry remains independently managed. |
| `stopped` -> `idle` (one-shot overwrite) | SWE-agent's joined thread is no longer alive when `_record_thread_completion()` runs after its `stopped` write. | Runner overwrites the file with `idle`, logs usage, takes a final snapshot, attempts `conversation.close()`, and exits Docker. No inbox/outbox bridge ran; registry can later be reconciled as `CRASHED` after tmux exits. Thus the final file value on a successful one-shot run is `idle`, not `stopped`. |
| Any unheld loop status -> `stopped` (sentinel) | Long-lived runner sees `inbox/SHUTDOWN` after its bridge and inbox processing in a loop pass. | Runner writes `stopped`, leaves loop, snapshots usage, attempts `conversation.close()`, and exits Docker; in-flight work and pending queues are not guaranteed finished. Sentinel is not removed. A held runner skips the sentinel until resumed. Registry is not changed by this write. |
| Any loop status -> `stopped` (interrupt) | Runner catches `KeyboardInterrupt` inside the loop. | Runner writes `stopped`, exits loop, snapshots usage and attempts conversation close. Registry and pending inbox/outbox files are not changed by the write. |
| Any active status -> `stopped` (manager) | `SessionManager.stop_session()` finds the registered session, e.g. on issue closure or hard stop. | Manager stops the container, kills tmux, saves registry `STOPPED`, and writes `stopped` to the status file if its workspace exists and the write succeeds. Runner may have been killed mid-turn without closing its conversation or draining queues. Stopped sessions are excluded from daemon outbox scans. If the file write fails, it logs the error and the old runner status can remain. |

Repeated `running` writes can occur for multiple inbox triggers without an
intervening `idle`. A quickly finished turn can make `idle` follow `running`
immediately. Bad inbox JSON is logged and left for retry; duplicate keys are
skipped and their files deleted without changing status. The outbox bridge logs
errors without changing status, including connection resets after container
shutdown. A process killed between writes can leave `starting`, `running`,
`idle`, or `paused` on disk even when its tmux pane is gone.

## Registry-only transitions and relaunch

| Event | Preconditions | Postconditions for session, runner, conversation, inbox/outbox |
| --- | --- | --- |
| `STARTING` -> `RUNNING` | `reconcile_tmux()` sees a live pane and no runner-reported crash. | Registry changes without a status-file write; conversation may still be starting. Queues unchanged. |
| Nonterminal -> `CRASHED` | Reconciliation sees runner `crashed`, a free `runner.lock` without a final `stopped`, or (before the runner has taken its lock) a missing tmux session. | Registry changes and the daemon rewrites `status.json` to `crashed`. Conversation cleanup and empty queues are not implied. Already `STOPPED`/`CRASHED` rows are skipped on later reconciliations. |
| Nonterminal -> `STOPPED` (clean exit) | Reconciliation sees a free `runner.lock` after the runner wrote `stopped` (shutdown sentinel, interrupt, or a finished one-shot swe-agent). | Registry changes; `status.json` already says `stopped`. No crash notification. |
| Active -> `PAUSED` -> `RUNNING` | Daemon reconciles soft run control; the runner polls it independently. | Registry bookkeeping can precede the runner's pause/resume and status-file write; conversation and queues remain as they were until the runner acts. |
| `STOPPED` or `CRASHED` -> `STARTING` (restart) | Daemon restarts/resumes a session, for example re-delegating its issue. | `start_session()` attempts to remove stale `status.json` and launches a new runner using the same workspace and, when compatible, persisted conversation history. Inbox/outbox files are **not** removed with status snapshots. New runner writes `starting`; failed removal can expose an old value until then. |
| `WAITING` or `IDLE` | Registry enum defines both, but this runner/daemon lifecycle does not assign them in normal execution. | Runner `idle` is a file status, not a registry transition. Neither enum value implies empty queues. |

The daemon moves host outbox `action_*.json` files to `processed/` or `errors/`
when scanning active sessions, independently of runner status. A closed issue
only selects a cosolver still active in the registry; an already `CRASHED`
cosolver is not stopped by `handle_issue_closed()`. To diagnose closeout, check
both registry and status file, tmux/container liveness, and pending queue files.
See [app.md](app.md) for routing and daemon polling.

## Runner liveness

Each runner holds an exclusive `flock` on `<workspace_dir>/runner.lock` for its
whole life ([runner_lock.py](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/runner_lock.py)), and the OS
releases it however the process exits. `reconcile_tmux()` tests it without
blocking, so a runner that is `kill -9`'d or OOM-killed is marked `CRASHED` on the
next poll even though its launcher keeps tmux open for another hour. A workspace
with no lock file yet (a runner still starting, or one from before the lock)
falls back to the tmux check. The heartbeat roster shows the runner's own phase
(`running` or `idle`) for registry-`RUNNING` sessions, and lists `crashed` ones.

## Design review: known problems and a proposed simplification

This section records the current design's weaknesses and a target design. It is
analysis, not yet implemented behavior.

### Root flaw

The dying process is responsible for writing its own terminal state.
`status.json` is only ever written by the runner itself
([base_runner.py](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/base_runner.py)). A runner that is
`kill -9`'d, OOM-killed, or whose container is force-terminated after the SIGTERM
grace period cannot write `stopped` or `crashed`, so the last value it wrote —
`running`, written *before* `conversation.send_message` — stays on disk. The
daemon detects the dead pane in `reconcile_tmux()`
([session_manager.py](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/session_manager.py)) and marks
the **registry** `CRASHED`, but never rewrites `status.json`, so the two stores
diverge. This is the observed "killed runner stuck at `running`" bug.

`running` is the concrete symptom: it is written as a *statement of intent*
("about to run") but read as a *state* ("a turn is executing"), which is
indistinguishable from "the runner died mid-run."

### Other problems

1. **Two writers, two files, two overlapping state spaces, no single source of
   truth.** The runner writes `status.json` (`starting, running, idle, paused,
   stopped, crashed`); the daemon writes the registry (`starting, running,
   waiting, idle, paused, stopped, crashed`). Consumers must read both and
   reconcile them by hand.
2. **Dead enum members.** The runner never writes `waiting`; the daemon never
   writes `idle`. `SessionStatus.WAITING` and `SessionStatus.IDLE` have no
   assignments in `sciencehands/`.
3. **`crashed` covers only two crash paths.** The runner writes `crashed` only
   for the LLM probe ([base_runner.py](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/base_runner.py))
   and the initial-trigger failure
   ([base_runner.py](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/base_runner.py)). Every other
   crash (mid-loop kill, OOM, container teardown, hang) never writes `crashed`.
4. **"Terminal" states are not terminal.** The one-shot swe-agent writes
   `stopped` ([base_runner.py](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/base_runner.py)) and
   then unconditionally calls `_record_thread_completion()`, which sees the
   joined thread is dead and overwrites the file with `idle`. The final status
   for a *successful* one-shot run is therefore `idle`, not `stopped`.
5. **`idle` vs `running` is sampled, not evented.** The distinction is derived
   by polling `conv_runner.is_alive` once per loop pass, so `idle` lags and fast
   turns churn invisibly.
6. **`paused` is tracked three ways for one concept.** A local `held` bool,
   `status.json = paused`, and registry `PAUSED` all encode one bit across two
   processes, and the loop recomputes status from `held` on error.
7. **`ts` is written but unused for liveness.** Both `_write_status` sites stamp
   `ts`, but nothing reads `status.json`'s `ts`; the only staleness logic is a
   cosmetic age flag on `usage.json`
   ([app.py](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/app.py)). Liveness is inferred only from
   tmux pane existence, which is too slow (a pane can outlive the process) and
   too coarse (a live pane with a hung conversation looks healthy).

### Proposed design

Principle: the process that can be killed must never be responsible for
recording its own terminal state. The daemon, which outlives the runner, owns
all terminal states and derives them from heartbeat staleness plus liveness.

Split the overloaded status into two orthogonal channels:

1. **Runner heartbeat — non-terminal phases only.** Every loop pass the runner
   writes a phase and a fresh `ts`. Phases: `starting`, `working` (a turn thread
   is alive; replaces `running`), `waiting` (alive, no active turn, watching the
   inbox; merges `idle` and `waiting`), and `paused`. The runner never writes
   `stopped` or `crashed`. Optionally it drops a one-bit graceful-exit marker
   (for example an `exit.ok` file) right before an intentional close.
2. **Daemon-owned terminal states — derived, not reported.**
   - `crashed` = pane gone **or** `now - ts > K × interval` (heartbeat stale),
     with no graceful-exit marker. This catches `kill -9`, OOM, container
     teardown, *and* hung-but-alive runners uniformly, because a dead runner
     simply stops bumping `ts`.
   - `stopped` = the daemon ran `stop_session`, or a graceful-exit marker is
     present. Absence of the marker is what defines `crashed`, which is correct
     because absence is exactly what a killed process produces.
3. **Single source of truth for consumers: the registry.** `status.json` becomes
   purely the runner-to-daemon heartbeat; operators and `sciencehands status`
   read the registry only.

Benefits: the killed-runner bug disappears (staleness, not a self-write, drives
the transition); hung runners become detectable via `ts`; the runner drops from
six statuses to four phases with `idle`/`waiting` merged; terminal states have
exactly one writer; and the swe-agent `stopped`->`idle` overwrite and the
`held`-versus-status skew both disappear.

### Minimal migration order

1. Make `crashed` staleness-based in `reconcile_tmux` (add
   `now - ts > K × interval` beside the pane check) and have reconciliation write
   the terminal state into `status.json` as well, so terminal states have a
   single writer. This step alone closes the observed bug and the hang case.
2. Drop the runner's `crashed`/`stopped` self-writes (keep an optional
   graceful-exit marker) and stop `_record_thread_completion` from clobbering a
   terminal write.
3. Merge `idle` into `waiting`, delete the unused enum member, and stop reading
   `status.json` for lifecycle anywhere except reconciliation.

### Prior art and libraries

The core need — "the supervisor decides a killed process is dead, not the
process itself" — is a standard heartbeat-lease / visibility-timeout pattern.
**Liveness authority** (the actual bug) is best solved with a small primitive,
  not a framework.

Recommended primitive: **an OS advisory file lock as the liveness signal.**

On startup the runner acquires an exclusive `flock` on
`<workspace_dir>/runner.lock` (via `filelock` or `portalocker`) and holds it for
its entire life. The OS releases the lock automatically when the process exits
for **any** reason, including `kill -9`, OOM, or container teardown — the cases
where the runner cannot write its own status. The daemon then derives liveness
in `reconcile_tmux` with a non-blocking acquire:

```python
from filelock import FileLock, Timeout

def runner_alive(workspace_dir: str) -> bool:
    """A held runner.lock means the runner process is still alive.

    A non-blocking acquire that SUCCEEDS proves no live process holds it, so
    the runner is gone; failure to acquire means it is still running.
    """
    lock = FileLock(str(Path(workspace_dir) / "runner.lock"))
    try:
        lock.acquire(timeout=0)
    except Timeout:
        return True  # still held by a live runner
    else:
        lock.release()
        return False  # acquired freely -> no live holder
```

This replaces the current tmux-pane-existence check, which is both too slow (a
pane can outlive the process) and too coarse (a live pane with a hung
conversation still looks healthy). Advantages over a pure `ts`-staleness check:
death is detected immediately rather than after a timeout window, and there is
no cadence to tune. `psutil` (PID plus `create_time()` to guard against PID
reuse) is a viable alternative primitive, but the lock needs no PID bookkeeping
and cannot be fooled by PID reuse.

Keep the `ts` heartbeat as a secondary signal for the **hung-but-alive** case
(the runner process is up and holds the lock, but its conversation has stalled):
stale `ts` beyond a generous timeout flags a stuck runner for the operator even
though the lock is still held. Lock-released is the authority for `crashed`;
stale-`ts`-while-locked is a softer "stuck" warning.

One caveat for this deployment: the lock file must live on a filesystem where
advisory locks behave correctly and be checked from the same host that holds it.
The runner process runs on the host (in tmux), so a host-side `runner.lock` in
the session workspace is checked by the host daemon — no container or network
filesystem is involved, and `flock` semantics hold. Do not place the lock on a
path that is only valid inside the agent container.

Net: adopt the lock primitive for liveness (migration step 1), optionally adopt
`transitions` for transition validity, and leave Temporal/ROS-scale machinery
out until durability and retry needs actually grow into them.