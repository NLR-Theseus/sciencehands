# Session and conversation lifecycle contracts (LOCKED BY @pemami4911)

**Status: proposed design, not implemented behavior.** This document defines
the intended contracts for `start`, `pause`, `stop`, `resume`,
`reset-conversation`, and `reset-repo`, and the shared foundations needed to
enforce them. The [App documentation](./app.md) describes current operation.

The motivating failure is a crashed runner whose detached agent-server
container survives: `reset-conversation` correctly refuses to reset a live
container, but the daemon skips crashed sessions when processing an explicit
`stop`. Fixing that guard alone would not address failed teardown, concurrent
commands, or reset racing a relaunch.

This proposal is independent of the runtime-layout work. It does
not decide whether `SCIENCEHANDS_RUN_ROOT` holds one repository or several,
remove path settings, or prescribe a new storage layout.

## 1. Define the contracts

### Separate intent, health, resources, and conversation identity

These are different facts and must not be inferred from one another:

| Fact | Meaning |
|---|---|
| Desired control mode | Whether the operator permits execution: running, paused, or stopped |
| Runner health | Whether the runner is starting, executing, idle, failed, or has exited |
| Observed resources | Whether the runner, tmux session, and attributed agent containers actually exist and can act |
| Lifecycle operation | Which pause, stop, launch, or reset is requested, in progress, completed, or failed |
| Resume eligibility | Whether an operator-stopped session is permitted to restart |
| Conversation identity | The stable session key and current conversation epoch |

`crashed` means runner failure was reported or inferred. It does not prove
that the runner has exited, its container is gone, or its conversation is safe
to reset. Preserve that diagnostic even if an explicit stop subsequently
cleans up its resources.

A completed hard stop is a verified resource outcome, not another name for a
crashed runner. A paused session remains live and retains its checkout.
Neither pause nor stop retires its conversation.

### Scope and command outcomes

- Resolve the repository and session scope once and use that identity for
  observation, mutation, acknowledgement, and recovery. Include the configured
  GitHub host in repository identity where deployments can use different hosts.
- Repository operations must not mutate another repository's resources or
  metadata, regardless of storage layout.
- Issue-scoped control applies to sessions serving that issue. Determine holds
  from the target session, not merely the issue number on an incoming trigger
  routed to the repository's coadvisor.
- Preserve the existing resume scoping: an issue resume removes its override
  and follows the repository mode; a repository resume clears issue holds.
  Therefore an issue resume does not release a repository-wide pause.
- An exclusive reset takes precedence over ordinary repository and issue modes.
  It cannot be released accidentally by `start` or `resume`.

Request acceptance and operation completion are distinct outcomes. The existing
asynchronous control interface may acknowledge that a request was durably saved,
but must label it **requested**, not completed. A request-only successful exit
does not prove teardown or pause acknowledgement.

Completion output requires a durable acknowledgement of the corresponding
operation and its scope. Failures must name the failed step, resources whose
state is unknown or still live, and the recovery action. Polling cadence is not
a completion deadline.

### `start`

`start` launches the intended daemon, not a duplicate owner of the same
repository/role. Starting the daemon does not itself prove an agent is running.

Preserve the existing distinction between default start, which releases ordinary
operator holds, and `--keep-hold`, which preserves them. Both paths must:

1. Use the same resolved runtime identity as the launched daemon.
2. Respect an unfinished stop before allowing its sessions to relaunch.
3. Preserve an active or failed reset safety hold.
4. Check the effective mode before every session launch and before initial
   agent execution, including delegated and ephemeral agents.

Stopping the daemon process is not equivalent to `sciencehands stop`.
Containers and runners may outlive it. Diagnostics and recovery instructions
must make that distinction explicit.

### `pause`

Pause requests a soft hold. An active agent finishes its current step and
acknowledges that it is no longer executing further steps or consuming work.
Until then, report pause requested or pending, not an observed completed pause.

Keep the container, checkout, persisted conversation, and queued work. Do not
start new sessions covered by the hold. Existing runners and all launch paths
must honor the same effective scope.

Control observation must remain responsive while waiting for a conversation
turn to finish; an unbounded thread join cannot replace the control loop.
If a tool or turn cannot yield promptly, report that the pause remains pending
rather than claiming completion based on the polling interval.

The remote SDK's run-waiter can remain alive while execution is paused.
Soft resume must restart server-side execution, not just check that waiter.

A failed runner remains failed. Recording a desired pause must not convert its
health into a healthy paused runner.

### `stop`

An explicit stop is authorization to discard the target containers' local
checkouts, including unpushed work. It is not authorization to delete host-side
conversation history.

Process the request regardless of whether a session is running, paused,
crashed, or previously labelled stopped. Reconcile recorded resources and
positively attributable leftovers; do not assume a terminal registry status
means cleanup already succeeded.

A stop is **completed** only when:

1. The operation owns the target scope and prevents a concurrent relaunch.
2. Target runner processes have exited and their tmux sessions are absent.
3. All positively attributed target agent containers have been removed.
4. Resource observation has no unresolved errors.
5. The completion and applicable resume eligibility are durably recorded.

Use the existing container-first teardown ordering, then terminate the runner
and tmux session. Verify the final outcome after both steps: a runner must not
be able to create another container while teardown is in progress.

Container-stop, tmux, or observation failures leave cleanup incomplete and
retryable. Do not publish completed stop, remove the remaining resource handles,
or permit reset merely because a teardown command was attempted.

If no daemon is available, a saved request remains pending until a verified
owner executes it. Recovery instructions must explain this and preserve the
hold when starting an owner, rather than imply that repeating the request
performs cleanup. Any future direct CLI execution must use the same ownership
and teardown mechanisms, not a second implementation.

Repeated stops are idempotent: retry incomplete cleanup, verify already-clean
resources, and do not duplicate resume records or retire conversations.

### `resume`

Resume from pause continues the same live conversation and checkout.
Resume from a completed hard stop launches a new container and checkout using
the current conversation epoch and retained host workspace.

Hard-stop resume eligibility belongs to a durable operator-stop operation,
not to a generic `stopped` status. Record the intent before teardown so an
interruption cannot leave a stopped session without its resume record.

The following do not independently authorize automatic restart:

- A crash without an explicit operator stop/recovery operation.
- An agent's normal completion, including a one-shot SWE task.
- An issue-closed retirement.
- Teardown or invalidation by `reset-repo`.

Explicitly stopping a crashed persistent session can make it eligible after
verified cleanup. Completing a one-shot task does not make that task eligible
for replay as persistent work.

A resume cannot overtake an unfinished stop. Finish or recover that operation
before launching once. Preserve restart intent across launch failures and
daemon interruption; reconcile whether a runner already exists before retrying.
Do not treat successful tmux creation as proof of healthy runner startup.

### `reset-conversation`

By default, reset retires exactly one selected conversation by incrementing its
epoch and clearing the saved agent-spec fingerprint. Preserve the retired store
and reset audit history. It neither deletes history nor independently grants
resume eligibility.

Selection remains repository-scoped. `--coadvisor` selects the coadvisor;
`--issue N` selects sessions associated with that issue and must resolve to
exactly one session for a single reset. Incorporate a `--session-id ID` selector to select
an exact tracked session, including a persisted SWE-agent conversation.
Without a selector, proceed only if the repository has exactly one matching
session. Refuse ambiguous selection and list candidate IDs; `--all` is the
explicit batch mode.

Do not implicitly hard-stop a live session: discarding its checkout remains an
explicit operator decision. For a reset to commit:

1. Complete confirmation without holding a lock indefinitely.
2. Acquire exclusive ownership against launch, resume, and other resets.
3. Revalidate the selected session, conversation state, and actual resources.
4. Require no live runner or agent container and no unknown observation result.
5. Atomically write the new epoch and audit entry before releasing ownership.

A container that disappeared while its runner can still launch a replacement
is not sufficient evidence of quiescence. A resumed session during confirmation
must cause revalidation to refuse the reset, not an epoch change under a writer.
If another reset has already retired the confirmed epoch, refuse the stale
confirmation instead of retiring the next epoch on the operator's behalf.

A missing conversation store is an explicit no-op. A malformed or unreadable
existing state is a recovery error, not an instruction to adopt epoch zero.
Incoming work remains queued unless a separate documented policy invalidates it;
retiring one conversation is not a repository wipe.

#### `reset-conversation --all`

The proposed `--all` flag selects every tracked session's conversation in the
resolved repository, including stopped and crashed sessions. It does not select
other repositories or discover arbitrary untracked conversation stores.
`--all`, `--issue`, `--coadvisor`, and `--session-id` are mutually exclusive
selectors.

Snapshot the target session IDs and process them in a stable order, one at a
time, using the same reset operation as the single-conversation command.
Present the selected targets for confirmation before processing; `--yes` skips
confirmation, not resource checks or lifecycle ownership.

Each reset independently acquires ownership, revalidates its target and
resources, and commits its epoch change. Do not hold one repository-wide lock
for the entire batch or imply that the batch is an atomic transaction. Sessions
created after target enumeration are not silently added.

Continue through the remaining targets after an individual reset fails. A live
or unknown resource state, corrupt conversation state, or a target that
disappeared is a reported failure, not permission to stop it implicitly or skip
it silently. A target with no persisted conversation remains an explicit no-op.
Command-wide failures, such as an inability to enumerate targets safely, abort
with an error rather than pretending to have processed the batch.

Report each target's outcome and a final summary of conversations reset,
no-ops, and failures. Return a nonzero exit status if any target failed.
Successful resets remain committed even when another target fails; do not roll
them back or retry them as part of recovering a failed target. The batch does
not resume sessions automatically.

### `reset-repo`

Reset is a coordinated destructive operation, not just a temporary ordinary
stop mode. It must:

1. Persist reset intent and acquire exclusive repository lifecycle ownership.
2. Prevent all launches and delegated work, regardless of issue overrides.
3. Quiesce every applicable daemon before it can act on an older control
   snapshot; allow read-only polling only if queued work remains isolated.
4. Perform and verify local teardown before retiring conversations or mutating
   GitHub. Abort the destructive phase if a resource remains live or unknown.
5. Retire affected conversations and invalidate pre-reset resume records and
   queued work, including host inboxes, outboxes, and the repository spool.
6. Record progress through GitHub operations, which cannot form one atomic
   transaction or be assumed reversible.

Keep retired history for inspection. Distinguish pre-reset work from valid
post-reset work; arriving during the reset does not by itself make a trigger
valid for the new repository state. A lifecycle generation or equivalent
durable boundary can identify stale work without deleting historical evidence.

On successful completion, restore ordinary operator control only if the reset
still owns that state revision. Preserve newer operator requests. Any session
started afterward must use the post-reset conversation/work boundary, never
restart an old issue merely because it was stopped during the reset.

**Recommended failed-reset policy:** retain an explicit safety hold until
operator recovery. Do not silently restore running in a `finally` block after
partial teardown, conversation retirement, or GitHub mutation. Report which
steps completed and which did not; do not claim rollback.

If the reset process crashes, OS ownership is released but its durable operation
record remains incomplete. A replacement owner diagnoses and recovers it;
ordinary start must not interpret it as a leftover pause to clear. Recovery
must explicitly decide whether to finish the reset or release the hold against
the partially changed repository.

Cancellation before committing reset intent leaves existing lifecycle state
unchanged.

## 2. Fix shared foundations

These mechanisms should be shared by CLI, daemon, runner, and reset paths.
Prefer the existing file-based architecture where it can enforce the contracts;
no new service or configurable storage system is required by this proposal.
Exact record schemas and helper APIs belong to the implementation change.

### Resource observation

Use one observation model with explicit present, absent, and unknown outcomes
for runners, tmux, and containers. Return attribution and failure details, not
just a boolean derived from registry status.

- Runner locks provide process-liveness evidence, not Docker-liveness evidence.
- A tmux pane can outlive its runner and is not proof of agent health.
- Missing `container.id` is not proof that no container exists.
- A confirmed missing Docker object is absent; permission errors, an unreachable
  Docker daemon, malformed output, and timeouts are unknown.
- Validate ownership when using recorded IDs or discovering containers. A name
  prefix alone does not authorize stopping another user's container.
- An un-attributable container is never silently adopted or killed. Report
  relevant discovery uncertainty without claiming the repository is clean.

Do not reset or publish successful teardown while required observations are
unknown. Keep observation errors visible to the operator.

### Teardown verification

Use one teardown routine for operator stop, repository reset, and clearing old
sessions. It consumes owned resource observations, attempts cleanup, then
re-observes the final state.

Return a structured outcome naming what was removed, what remains, and what
could not be verified. Callers must not count attempted stops as successful
cleanup. Preserve enough attribution to retry failures, and verify cleanup
before deleting the workspace or registry records that identify resources.

Automatic crash detection records health and diagnostics. It must not silently
perform destructive checkout cleanup; explicit stop/reset authorization is
the boundary for that action.

### Transactional state updates

Atomic replacement prevents partially written JSON; it does not prevent
concurrent writers from losing updates.

- Serialize read-modify-write operations and read fresh state within the
  transaction. Do not write a stale whole-registry snapshot under a write-only
  lock.
- Use unique temporary files for atomic replacement and preserve the last valid
  committed state on write failure.
- Include operation identity and state revision so acknowledgements and recovery
  apply to the correct request. Restore only fields/revisions an operation owns.
- Persist operation intent before external side effects; then record verified
  progress. Reconciliation must recover interruptions between registry, control,
  conversation, and resource changes.
- Make retries idempotent: avoid duplicate runner launches, resume entries, or
  epoch increments for recovery of the same reset operation.
- Do not acknowledge durable completion until its records are committed.
- Distinguish absent first-run state from corrupt existing state. Surface
  corruption instead of defaulting a held repository to running or a retired
  conversation to epoch zero.
- Retain queued work until delivery is acknowledged, or durably transfer it to
  in-flight processing. Removing the spool before later polling/dispatch can
  fail must not lose accepted work.

### Lifecycle ownership

Separate short metadata transactions from exclusive lifecycle operations.
Pause/stop requests may be recorded while another operation runs, but conflicting
side effects must not execute concurrently.

- Permit one daemon owner per repository/role, while supporting distinct roles
  on the same repository through coordinated metadata updates.
- Permit one live runner owner per session. Failure to acquire ownership is a
  launch failure; never continue or unlink a live owner's lock.
- Serialize launch, teardown, conversation reset, and repository reset for
  overlapping scopes. A repository reset covers every role and issue.
- Recheck operation ownership, revision, and effective control at launch and
  dispatch boundaries, not only at the beginning of a poll cycle.
- Apply the same checks to direct delegation and ephemeral agents.
- A process dying releases OS locks but does not prove cleanup or erase durable
  intent. The next owner observes resources and recovers incomplete operations.
- Daemon discovery must verify runtime/repository/role identity. A substring
  `pgrep` match is not sufficient ownership or readiness evidence.

These guarantees must hold whether the future runtime layout is one root per
repository or a shared root with isolated repository storage.

## 3. Implementation priorities

The contract above is locked. These buckets prioritize delivery; they do not
rewrite its guarantees or imply that the critical subset completes the full
contract. Fix concrete failures with the smallest shared mechanisms that enforce
the relevant guarantees, rather than requiring a general lifecycle framework
before repairing the commands.

Classify by consequence, not by how extensive a change sounds:

- **Critical:** an ordinary supported operation is ineffective, can mutate live
  state, can lose accepted work/state, or can destroy the wrong resources.
- **Would be nice:** additional functionality or stronger recovery from process
  interruption, where ordinary operation can work safely without it.
- **Can wait:** deeper recovery automation, historical observability, and
  exhaustive hardening beyond the functional and safety fixes.

### CRITICAL (Must Fix)

| ID | Change | Why it must be fixed |
|---|---|---|
| C1 | Reconcile resources on explicit stop regardless of `crashed`/`stopped` status; distinguish absent from unknown; verify teardown and retain failed-cleanup handles | The reported stop/reset deadlock makes reset unusable. Treating Docker failures as absence can also permit a reset while a container remains live. |
| C2 | Require actual runner/container quiescence for conversation reset; revalidate after confirmation and serialize against launch/resume/reset | A registry label or one early inspection cannot protect the persisted conversation from concurrent writers. Unknown liveness and corrupt epoch state must refuse reset. |
| C3 | Enforce effective holds at startup, initial agent execution, delegation, and dispatch; keep pause observation responsive while waiting on turns | Stop/pause are not functional controls if an agent can start or continue consuming work through an unchecked path. Start must inspect the same runtime/control state as its daemon. |
| C4 | Serialize fresh metadata updates and conflicting lifecycle side effects; retain normal stop/resume eligibility; enforce one live runner per session | Supported concurrent CLI/daemon writers must not erase sessions, holds, or resume records. Resume must not overtake incomplete teardown or restart completed/retired work. Unique temporary files and fresh reads are part of this fix, not optional polish. |
| C5 | Make repo reset exclusive and repo-scoped, verify teardown before mutation, preserve newer operator commands, and retain a visible safety hold on failure | A live agent can undo a reset; a failed reset must not silently resume into partially changed GitHub state. Reset/clear must not destroy another repo's resources. This does not require the separate runtime-layout redesign. |
| C6 | Invalidate stale pre-repo-reset inbox/outbox/spool work and resume records; prevent routine poll/dispatch errors from losing accepted queued work | Fresh conversations are insufficient if old delegations execute again. Removing queued work before a fallible delivery step silently loses it even without a process crash. |

Basic truthful outcomes are included here: report requested versus verified
completion, surface errors, and provide an actionable recovery path. A request
can remain asynchronous; a new blocking CLI mode is not required to fix these
failures. Normal pause/hard-stop/resume history and checkout semantics must
continue to work.

### WOULD BE NICE

| ID | Change | Why it can follow the critical fixes |
|---|---|---|
| N1 | Add sequential `reset-conversation --all`, with per-target safety, continue-on-failure behavior, and aggregate results; integrate exact-session selection (`--session-id`) | These improve selection and convenience. Existing single-session resets remain functional without batch mode; do not weaken their safety while adding it. |
| N2 | Add richer durable pause/start/completion acknowledgements and operator-facing progress/status details | Basic honest requested/completed/error reporting is critical. A comprehensive acknowledgement/status presentation is additional usability work. |
| N3 | Recover automatically from interruption between stop intent, teardown, restart, and acknowledgement | Persisting normal eligibility and refusing unsafe transitions are critical. Automated recovery across every process-death window is stronger availability than the initial repair requires; an explicit failed/pending operation with manual recovery is an acceptable interim state. |
| N4 | Recover in-flight queued work across daemon termination, with replay deduplication | Preserve queues through ordinary dispatch failures now. Recovery when the process dies after work was delivered but before acknowledgement needs additional delivery bookkeeping and is a separate increment. |

An interim implementation must visibly refuse or expose incomplete operations
when its recovery capability is insufficient. "Can follow" never means quietly
declare an operation complete, discard its work, or resume a failed reset.

### DOESN'T RENDER SOMETHING NON-FUNCTIONAL, CAN WAIT

| ID | Change | What is sufficient before this work |
|---|---|---|
| W1 | A comprehensive per-step GitHub reset journal and automated continuation of a partially completed destructive reset | Keep the durable failed-reset hold, report known completed/failed steps and actual remote state, and require explicit operator recovery. Do not promise rollback or automatic completion. |
| W2 | Full historical crash/operation diagnostics and standardized long-term acceptance-evidence reporting | Preserve the actionable latest failure and retired conversation history, and retain enough sanitized evidence to diagnose the acceptance run. A complete historical reporting system is not needed for commands to work. |
| W3 | A generalized operation-record schema, recovery framework, or broad helper/API refactor beyond the shared primitives needed by C1-C6 | Use narrow shared observation/teardown, fresh transactional updates, and scope ownership. Do not make a general framework a prerequisite for fixing the current deadlocks and unsafe transitions. |
| W4 | Exhaustive interruption-window, repeated stress, and environment/role-combination matrices beyond the specified acceptance scenarios | Run the targeted regression and live cases for each delivered guarantee. Broader resilience coverage can follow; it must not replace or delay tests proving the concrete fix. |

The runtime-root layout and removal of independent path settings remain a
separate improvement, not a hidden prerequisite or extra item in these buckets.

### Staged acceptance

The live scenarios below remain the full locked-contract acceptance gate.
Earlier changes may demonstrate acceptance of their explicitly stated subset;
they must not claim full lifecycle acceptance while deferred requirements are
unimplemented or their tests are skipped.

| Delivery bucket | Required live coverage |
|---|---|
| Critical repair | L1-L6, the normal concurrency/ownership portions of L8, L9, L11-L13, and queued-work preservation through ordinary delivery failures from C6 |
| Nice-to-have functionality/recovery | L7, L10, the interrupted in-flight delivery/replay portions of L14, and additional acknowledgement/progress assertions from N2 |
| Can wait | Expanded historical reporting, automated partial-reset continuation, and exhaustive stress/fault variants; these are not prerequisites for the targeted live scenarios |

Where a scenario mixes guarantees, split it into named assertions or test cases.
For example, preventing stale pre-reset work from replaying is critical and
covered by L11; recovering an already-delivered trigger after a forced daemon
termination is N4. Do not label an entire mixed scenario optional and omit its
critical assertions.

## Implementation acceptance cases

The follow-up implementation should add focused tests for these boundaries,
alongside the existing lifecycle tests:

| Case | Required result |
|---|---|
| Crashed runner with surviving container | Explicit stop verifies cleanup; reset no longer loops on an ineffective instruction |
| Container already absent, runner still alive | Stop terminates the runner; reset cannot race replacement-container creation |
| Docker inspect/stop error or timeout | Unknown/incomplete result is visible, retryable, and blocks destructive reset |
| Paused or waiting runner with unknown container state | Conversation reset refuses rather than trusting an incomplete status list |
| Stop interrupted before completion bookkeeping | Recovery finishes cleanup and preserves correct resume eligibility |
| Concurrent CLI and daemon metadata updates | Neither request nor resume record is lost |
| Two daemon roles sharing metadata | Neither role erases the other's sessions or launches duplicate runners |
| Resume during reset confirmation | Reset revalidates under ownership and does not edit a live conversation |
| `--session-id` with several sessions on one issue | Reset only the exact repository session, including SWE-agent conversations; do not change restart eligibility |
| `reset-conversation --all` with mixed safe, live, and missing-store targets | Process sequentially; preserve successful resets, report no-ops, continue after individual failures, and exit nonzero if any fail |
| Sessions added during an `--all` batch | Only the enumerated repository targets are processed, with per-target revalidation |
| Start or delegated launch while held | No initial agent execution escapes the effective hold |
| Pause while waiting for a previous turn | Control remains observable; pause acknowledgement reflects actual execution |
| Issue-closed or one-shot completion | Ordinary resume does not replay completed work |
| Repository reset with issue overrides | Exclusive reset quiesces every affected session |
| Reset interrupted after partial mutation | Durable failed/incomplete operation remains visibly held for recovery |
| Operator command during reset | Completion does not overwrite the newer request |
| Old inbox/outbox/spool work after repo reset | Stale work is not dispatched into the new repository lifecycle |
| Corrupt control or conversation state | Explicit recovery error; no implicit resume or epoch rollback |
| Clearing sessions with another repo present | Only the selected repository's resources and metadata change |

Unit tests should inject resource failures and deterministic write interleavings
without touching live Docker, tmux, GitHub, or operator state. That restriction
does not apply to the live integration suite: those tests must use real Docker,
tmux, and GitHub and are also required for acceptance. This document specifies
tests; it does not implement or run them.

## Mandatory live integration acceptance

The lifecycle implementation is not accepted until every applicable case below
has passed in an explicitly provisioned integration environment. A default
unit-test run, skipped live tests, CLI exit codes alone, or mocked Docker/tmux
responses do not satisfy this gate.

Use a live stop/reset/resume test as a
starting point. It drives reconciliation directly; acceptance must additionally
exercise actual CLI subprocesses and a separately running daemon. Otherwise
daemon discovery, polling, ownership, and restart behavior remain untested.

These tests may create and remove Docker containers and tmux sessions, interact
with real GitHub issues and branches, and reset explicitly designated disposable
repositories. Real service interaction is required, not prohibited; isolation
limits which resources the tests may affect.

### Environment and isolation

- Require explicitly designated disposable GitHub repositories and issues,
  test-only credentials, a real agent-server image, Docker, tmux, and a reachable
  configured LLM. Repository-reset cases require authorization to destroy the
  designated repository contents. These are paid, destructive tests.
- Give each run isolated runtime, control, configuration, and authentication
  state using the supported runtime configuration. Never read or modify the
  operator's session registry or reuse an existing production runner.
- Start real daemon and CLI processes against that isolated state. Record exact
  process IDs, session IDs, and container IDs and verify readiness before acting.
- Observe the actual runner lock/process, tmux session, Docker object, persisted
  conversation events, and operation acknowledgements. For cases requiring a
  healthy agent, require a persisted tool step or agent response, not merely a
  created container or conversation directory.
- Use deterministic barriers at operation boundaries for race and interruption
  cases. Narrow fault injection may interrupt an owned process or deny an owned
  operation, but must not replace the resource observations or teardown being
  tested with success-shaped mocks.
- Do not stop the host's Docker daemon, kill processes by name, remove a shared
  run root, or reap containers by prefix. Fault injection and cleanup must target
  only resources positively owned by the integration run.
- Use bounded monotonic deadlines and retain diagnostics on timeout. Arbitrary
  sleeps and the advertised poll cadence are not evidence of completion.

### Required scenarios

| ID | Live scenario | Required evidence |
|---|---|---|
| L1 | Persistent coadvisor and cosolver: start, pause, resume, stop, resume | Start produces a healthy runner. Pause acknowledges no further execution while keeping the same container, checkout, and conversation ID. Soft resume continues them. Hard stop removes the old container, runner, and tmux session. Hard resume starts exactly one new runner/container with a fresh checkout, the same conversation ID, and retained history. |
| L2 | Co-advisor, cosolver, and interrupted SWE agent: stop, reset, resume | Exercise role/issue/exact-session selection as appropriate. Verified stop precedes reset. Epoch increments once, the retired store remains, and hard resume creates a different conversation ID and container. Persisted events show the fresh conversation and actual agent progress without restoring the old task history. |
| L3 | Completed SWE task and issue-closed cosolver | Allow the one-shot task to finish and close the disposable issue through GitHub. Verify retirement is observed by the daemon. Ordinary resume does not replay either completed task. Resetting their persisted conversations by exact session ID does not independently make them resumable. |
| L4 | Crashed runner with a surviving container | Interrupt only the test runner by its recorded PID and confirm its actual container survives. The daemon reports runner failure. Explicit stop removes the leftover container and tmux session, preserves crash diagnostics/history, and acknowledges verified completion. Reset then succeeds instead of repeating an ineffective stop instruction. |
| L5 | Resource absence and observation/teardown failure | Cover an already-removed container with a still-live runner, plus narrowly injected inspection and stop failures for owned resources. The first case still terminates the runner. Failed/unknown observations or cleanup do not publish completed stop, permit reset, or lose resource handles. Restoring access and retrying completes verified cleanup. |
| L6 | Held startup and delegated work | Start an owner with `--keep-hold` against paused/stopped state; attempt delegation to a held issue and exercise all agent launch paths. No initial agent execution or consumption escapes the effective hold. Default start releases only ordinary holds, not unfinished stop/reset operations. Pause remains observable while the coadvisor waits on a previous turn. |
| L7 | Interrupted stop and interrupted restart | Terminate the test owner after durable stop intent but before completion recording, then restart it held. Verify resource reconciliation and resume eligibility survive. Also interrupt after a resumed runner exists but before restart acknowledgement; recovery detects it and does not create a second runner or discard restart intent. |
| L8 | Concurrent owners and operator commands | Run coadvisor and simulated-advisor owners on the same repository, and attempt a duplicate owner for one role. The duplicate is refused; distinct roles do not lose each other's registry entries. Overlap CLI control requests with stop bookkeeping and verify acknowledged requests and resume records survive with the correct revisions. |
| L9 | Conversation-reset races and invalid state | Resume during reset confirmation and race two resets using barriers. Reset never writes beneath a live runner/container; epochs and audit records correspond to committed operations. Corrupt only the test conversation/control state and verify explicit recovery errors, not epoch-zero adoption or implicit release of a hold. |
| L10 | `reset-conversation --all` | Enumerate real coadvisor, cosolver, and SWE conversations plus a missing-store target. Keep one target live to force an individual refusal, and add a session after enumeration. Observe sequential per-target operations, unchanged failed-target state, preserved successful epoch changes/retired stores, an explicit no-op, and a final nonzero exit with all failures reported. The late session and other repositories remain untouched; no session resumes automatically. |
| L11 | Successful repository reset | Seed only the disposable repo with content and pre-reset work in inbox, outbox, and spool; include issue-level holds. Execute the real destructive reset. Verify teardown completes before conversation retirement and GitHub mutation, every affected conversation is retired, stale work/resume records cannot reappear, and the expected blank/scaffold state exists on GitHub. No agent writes into the reset while it owns the scope. |
| L12 | Failed or interrupted repository reset | Cover failure before destructive mutation and interruption after a recorded partial GitHub mutation. Verify the actual remote state matches reported progress, the safety hold remains durable, and ordinary start/resume cannot clear it. Explicit recovery completes or releases the operation deliberately. A newer operator request is preserved rather than overwritten by an old snapshot. |
| L13 | Repository isolation during reset/clear | Keep a healthy session on a second disposable repo while resetting or clearing the first using the supported isolated runtime configuration. The second repo's processes, containers, conversation events, and metadata remain intact and continue operating. This tests ownership scope, not the separate runtime-layout migration. |
| L14 | Queued-work durability across interruption | Queue uniquely identified triggers while held; interrupt the test owner after queue transfer but before dispatch acknowledgement. Restart and resume. Verify every accepted trigger is recovered without loss or duplicate agent execution, and no stale pre-repo-reset trigger crosses the reset boundary. |

For L1 and L2, seed identifiable conversation history and an unpushed
container-local checkout change. Prove soft pause/resume retains both, hard
stop/resume retains history but loses the local checkout change, and conversation
reset retains the retired store but starts a new history. Do not infer these
properties solely from UUIDs or registry status.

For L10, verify `--all`, `--issue`, `--coadvisor`, and `--session-id` reject
conflicting selection before changing any epoch. Inspect operation records and
conversation events to establish one-at-a-time processing; final counts alone
do not prove sequential execution.

### Gate, evidence, and cleanup

Mark live cases with the existing `integration`, `docker`, `network`, `llm`, and
`slow` markers as applicable, and select them explicitly with the existing
`--run-integration` mechanism. The acceptance run must collect and execute every
required scenario and role variant. Missing credentials, skipped cases, timeouts,
or failed cleanup mean acceptance has not been demonstrated.

Record the tested commit, selected scenarios, role variants, results, and
sanitized diagnostics. Include operation revisions/outcomes, relevant epochs
and conversation IDs, process/container identities, and independently observed
GitHub state for reset cases. Do not publish credentials or raw private
conversation content as test evidence.

Cleanup must execute even when assertions fail, using only the recorded
test-owned identities. Verify that no integration daemon, runner, tmux session,
or container remains. Remove only explicitly identified scratch state and
authorized disposable GitHub content; preserve sanitized failure diagnostics.
Do not treat cleanup attempts as successful cleanup.
