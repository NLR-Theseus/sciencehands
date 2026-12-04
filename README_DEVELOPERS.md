# Developer guide [WIP] 

## Markdown web docs

To run the documentation locally:

1. Install the `docs` dependency group (zensical and mkdocstrings-python, pinned in `uv.lock`) into the project venv, and activate it:
   ```bash
   uv sync --group docs
   source .venv/bin/activate
   ```

2. Run the docs locally:
   ```bash
   zensical serve
   ```

3. Navigate to `http://localhost:8000` in your browser to view the docs.

Note: The `mkdocstrings` and `mkdocstrings-python` packages are required for API documentation generation.

Before opening a PR that touches the docs, run the same check CI runs (`.github/workflows/docs.yml`):
```bash
zensical build --clean
python scripts/ci/check_docs_links.py site
```
Zensical has no strict mode yet, so the link check is what catches a link to a missing page or heading. It also catches a relative link to a file outside `docs/`, which works on GitHub but breaks on the published site. Link to source files by their GitHub URL instead (`https://github.com/NLR-Theseus/sciencehands/blob/main/...`).

The site is published to GitHub Pages only from a repository that sets the repository variable `DOCS_DEPLOY` to `true` and its Pages source to "GitHub Actions". `NLR-Theseus/sciencehands` does; a fork only builds and checks the site unless it opts in.

## Building your own agent-server Docker image

See `docker/README.md` for instructions on building your own image from source. You can point `SCIENCEHANDS_AGENT_SERVER_IMAGE` to your custom image for development and testing.

## Docker tests on Linux

GitHub App token rotation publishes a private host token (`0600`) and a
container-readable copy in an inner directory. The outer auth directory is
owner-only (`0700`); only its inner `container/` directory is mounted read-only.
This allows the agent's UID 10001 to read rotating credentials without making
them accessible to other host users. Both copies are replaced atomically on
rotation. After upgrading this publisher, restart the daemon and agent sessions
so existing containers receive the new mount.

Start the Docker daemon and set `SCIENCEHANDS_AGENT_SERVER_IMAGE` to an image
containing the changes under test. Docker tests are excluded from the default
pytest selection; use `--run-integration` to enable them.

On Linux, if `host.docker.internal` does not resolve inside the agent container,
set the following before running the runtime-status live test:

```bash
export SCIENCEHANDS_RUNTIME_STATUS_TEST_LLM_HOST="$(docker network inspect bridge --format '{{(index .IPAM.Config 0).Gateway}}')"
```

This override is consumed only by
[`test_runtime_status_live.py`](tests/app/test_runtime_status_live.py). It points
the container at that test's deterministic OpenAI-compatible endpoint on the
host; it does not change `LLM_BASE_URL` or require a real LLM provider.

```bash
uv run pytest tests/app/test_runtime_status_live.py::test_runtime_status_refreshes_in_live_agent_server --run-integration -q -s
```

The command assumes a local Docker daemon and a container using the default
`bridge` network. For a different network, set the override to its reachable
host gateway instead. Do not use `127.0.0.1`: inside the container it refers to
the container, not the host.

Other Docker tests keep their own documented prerequisites and endpoint
settings. For tests using a host LiteLLM proxy, its container-facing URL must
also be reachable (for example, use the bridge gateway in `LLM_BASE_URL`, or
the test-specific URL option, when supported). The runtime-status override
does not rewrite those URLs or add a Docker hostname mapping. Tests that mock
Docker do not require this setup.

Docker agent and MCP smoke scripts accept `LLM_BASE_URL`. The ODR accounting
script's `--base-url` and the corporate-CA test's `ODR_CA_TEST_BASE_URL` take
precedence over that variable. These ODR options accept absolute HTTP(S) URLs,
including gateway IPs. For a host-local proxy on Linux:

```bash
export LLM_BASE_URL="http://$(docker network inspect bridge --format '{{(index .IPAM.Config 0).Gateway}}'):4000/"
```

Bind the proxy to the bridge gateway rather than `0.0.0.0`, so containers can
reach it without exposing it (and its default `sk-1234` key) to your network:

```bash
litellm --config litellm/config.yaml --host "$(docker network inspect bridge --format '{{(index .IPAM.Config 0).Gateway}}')"
```

Start Docker first: the gateway address exists only while Docker runs. The host
firewall must allow container access. Host-side tools reach the proxy at the
same gateway address, not `localhost`. This configuration does not change the
runtime-status test's separate fake endpoint.

For an unconfigured `LLM_BASE_URL`, `sciencehands init` detects native Linux
with a local Docker daemon and offers the resolved bridge-gateway URL. Accepting
it saves the literal URL, not a shell command. Configured URLs are preserved;
Docker Desktop retains the hostname default. Remote daemons and discovery
failures require a manually supplied container-reachable URL.
If the effective URL comes from the agent secrets file and differs from the
discovered Linux proxy URL, init shows both values and offers an explicit switch,
regardless of the existing hostname. Keeping the existing value is the default.
Switching saves the discovered URL in both host settings and the agent secrets
file. Shell and host-settings overrides remain unchanged.

### Container file access on native Linux

A bind mount keeps host ownership and mode on native Linux, unlike Docker
Desktop's file sharing. The runner therefore:

- **Conversation store:** grants the agent's UID 10001 and your user access with
  a default POSIX ACL, and denies other local users. Files the container creates
  inherit it, so `clear-sessions` can remove them. It falls back to the previous
  mode `0777`, with a warning, when `setfacl` is missing (package `acl`), the
  filesystem lacks ACL support, or Docker remaps container UIDs (rootless or
  `userns-remap`). macOS and Docker Desktop keep `0777`.
- **HPC credentials** (`.superfacility`, `SFAPI_KEY_PATH`, `/work/ssh`): copies
  them into the container at session start, owned by UID 10001 with their host
  modes, instead of mounting them. A `0600` key stays `0600`, which
  `sfapi_client` requires, and nothing on the host becomes more readable. This
  is the same on every platform. When the host files change, for example a
  renewed SSH certificate, the runner copies them in again before the session
  handles its next trigger.

Stores created before this change can contain directories only UID 10001 can
modify. `clear-sessions` handles them: when deleting a session workspace fails
with a permission error, it restores ownership to your user with a short root
container from the agent-server image (no network), then deletes again. If that
fails, it stops with an error and keeps the session, so you can retry.

## Prompt viewer

Inspect each agent's GitHub trigger prompts and its ordered messages, tool actions, and
observations from the persisted conversation event store under `~/.sciencehands_runs/`:

```bash
sciencehands viewer --port 8765
sciencehands viewer --archive-root <results-dir>/<benchmark> --port 8765
# python -m sciencehands.viewer --port 8765 also works
```

Open http://127.0.0.1:8765. You can also pass the benchmark directory with `--run-root`;
the viewer detects task archives by their `result.json` files. Each archived task has its
own sessions. Older task archives without an `agent_sessions/` event store remain listed
as "Agent events unavailable"; their GitHub `conversation.jsonl` is not agent reasoning.
The page checks for new events every three seconds and preserves expanded timeline entries
and scroll position across updates.

The index lists every coadvisor / cosolver / swe-agent session with role, repo, model, trigger count
and cost. A session page shows the system prompt, the (redacted) agent config from `meta.json`,
and each trigger's prompt, metadata, size stats and collapsible activity timeline; `/search?q=` greps across
all prompts and the diff form compares two prompts in a session. JSON at `/api/sessions` and
`/api/session/<session_id>`. The server binds loopback only and scrubs credentials, but the
prompts still contain private repo content — don't expose it. New benchmark archives copy
redacted agent events, not `.oh_secret_key` or the unstructured `_agent_steps.log`.

### Per-step LLM inputs

New conversations enable the OpenHands SDK's completion logging. The SDK streams
`LLMCompletionLogEvent` records into the persisted conversation event store and
writes host-side copies under `<session>/llm_completions/`; no additional Docker
mount is needed. Model overrides and the condenser inherit logging.

The agent-server image must include the telemetry-callback patch in
`sciencehands.openhands_patches`. The pinned SDK otherwise replaces telemetry
during lazy LLM registration, dropping the server's streaming callbacks and
falling back to writing a host-only path inside the container (typically
`Telemetry logging failed: ... Permission denied`). Rebuild the agent-server
image from this checkout and restart the runner to apply the patch; restarting
only the viewer does not fix capture. An existing conversation with logging
already enabled can resume, but requests lost before the fix cannot be recovered.
Release requirement: merge this change to `main` with a minor version bump, then
rebuild and publish the agent-server image so deployments receive the patch.

Expand **LLM inputs (captured SDK log, redacted)** inside an agent message or
action to fetch its capture by exact response ID. Multiple actions from the same
response share a capture. Separate **LLM request** timeline entries expose logs
by their event IDs, including condenser calls and failed requests without a
response ID. Captures contain the complete SDK-submitted messages (or Responses
API instructions and input), tool definitions, request settings, response and
usage. They are loaded only on expansion, and remain open during live updates.
The viewer separates system instructions, ordered conversation items, tool
definitions, request settings, token usage, and response output into expandable
sections. Text displays with real line breaks, and embedded JSON tool arguments
and results are expanded into readable fields. The complete **Raw SDK capture
(redacted JSON)** remains available without display transformations.
The redacted JSON endpoint is
`/api/session/<session_id>/llm-inputs?response_id=<id>` or `?log_id=<event-id>`.
Add `&format=html` for the viewer's readable HTML fragment.

This is SDK-level capture, not a byte-for-byte provider wire log: retries may
adjust parameters, tool definitions may differ from final serialized schemas,
and LiteLLM/proxy transformations happen downstream. Condensed context contains
the summary actually submitted, not every original event that summary replaced.
Missing or corrupt captures are explicitly unavailable, never reconstructed.

Previously persisted conversations restore their saved LLM configuration, so
restarting a runner does **not** enable logging for an older conversation. Use
`sciencehands reset-conversation --repo OWNER/REPO` (add `--issue N` for a cosolver
or `--coadvisor` when cosolver sessions also exist) to start a new conversation
when appropriate; the old store is kept. Captures cannot recover requests from
before logging was enabled.

Raw completion logs contain private conversation content and can contain secrets;
treat both the event store and host-side copies as sensitive. The viewer redacts
captures on read, but this does not sanitize the underlying files. Archived logs
work when their completion-log events are retained. The existing JSON keys
`turns`/`turn_count` and `#turn...` anchors are kept for compatibility; the UI
calls these groups **Triggers** because they represent injected conversation triggers.

## GitHub Actions Integration Tests

This repository also includes GitHub Actions integration scenarios that exercise
end-to-end GitHub behavior.

Workflows:
- [`.github/workflows/sciencehands-agentic-dispatch.yml`](.github/workflows/sciencehands-agentic-dispatch.yml): consolidated workflow for CI pytest (push/PR) and manual scenario execution

Required repo configuration:
- Secrets: `SCIENCEHANDS_GITHUB_APP_ID`, `SCIENCEHANDS_GITHUB_APP_PRIVATE_KEY`
- Variables: `SCIENCEHANDS_STAGING_REPO`, the `OWNER/REPO` of a disposable repository the scenarios act on. Push and PR runs use it, and a manual run uses it unless you pass `staging_repo`. Without it, the agentic scenarios are skipped and only `pytest` runs.

Run from GitHub UI:
1. Open **Actions** and select **ScienceHands Agentic Scenarios (Dispatch)**.
2. Choose inputs (`scenario`, `target_surface`, `dry_run`, `staging_repo`, etc.) and click **Run workflow**.
3. Inspect the job summary and per-scenario artifacts uploaded by the run.

Run from CLI:

```bash
gh workflow run sciencehands-agentic-dispatch.yml \
   -f scenario=all \
   -f target_surface=issue \
   -f dry_run=true \
   -f staging_repo=OWNER/staging-repo \
   -f staging_target_number=1 \
   -f cleanup_mode=always \
   -f production_enable=false
```

Then monitor and download artifacts:

```bash
gh run list --workflow sciencehands-agentic-dispatch.yml --limit 1
gh run watch
gh run download <RUN_ID>
```

Notes:
- Staging-only protection is enforced unless `production_enable=true`.

### Paid conversation-recovery regression

The opt-in test below uses real GitHub API calls, a real Docker agent server,
and paid LLM completions. It creates and closes one synthetic issue in the test
repository. It verifies successful execution, a real LiteLLM model-rejection
error persisted by OpenHands, failure visibility across runner polls, exactly
one automated recovery comment, and successful execution after a conversation
reset. No GitHub/LLM responses or conversation events are mocked.

```bash
# Supply these through the deployment's normal environment; do not commit secrets.
export SCIENCEHANDS_LIVE_GH_REPO=OWNER/test-repo
export SCIENCEHANDS_AGENT_SERVER_IMAGE=ghcr.io/nlr-theseus/agent-server-source-theseus:0.1.0-alpha
# Also required: GH_TOKEN (human account), SCIENCEHANDS_GH_APP_CLIENT_ID,
# SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH, LLM_API_KEY, LLM_BASE_URL.
# Optional: LLM_MODEL; defaults to litellm_proxy/gpt-5-mini.
python -m pytest --run-integration \
  tests/app/test_conversation_recovery_live.py -q
```

The GitHub App must be installed on the test repository with Issues write access.
Its independently minted test token is revoked at teardown. The human token
creates the incoming mention, keeping it distinct from the bot's own comments.
The test uses temporary conversation storage and its own container/host port,
and does not stop or reset a deployed Co-Advisor.

### Lifecycle live acceptance

The [session lifecycle contract](docs/sciencehands/session-lifecycle.md)
requires its live scenarios to run, not skip. `--lifecycle-acceptance` turns
any skipped integration test into a failure, so missing credentials or opt-ins
cannot pass as acceptance. Each live test also fails if a test-owned runner,
tmux session, or container survives its cleanup.

```bash
# Disposable repositories, issue, and credentials only; do not commit secrets.
export SCIENCEHANDS_LIVE_GH_REPO=OWNER/disposable-repo
export SCIENCEHANDS_LIVE_GH_ISSUE=1
export SCIENCEHANDS_LIVE_GH_SECOND_REPO=OWNER/second-disposable-repo
export SCIENCEHANDS_LIVE_RESET_REPO=OWNER/destructible-repo
export SCIENCEHANDS_LIVE_ALLOW_REPO_RESET=YES
export SCIENCEHANDS_LIVE_ALLOW_ISSUE_MUTATION=YES
export SCIENCEHANDS_LIVE_ALLOW_MULTI_REPO_CLEAR=YES
# Also required: SCIENCEHANDS_AGENT_SERVER_IMAGE, GH_TOKEN, LLM_MODEL,
# LLM_API_KEY, LLM_BASE_URL.
python -m pytest --run-integration --lifecycle-acceptance tests/cli -q
```


## OpenHands SDK issues we encountered

### `RemoteConversation` reports all-zero token usage mid-turn

**Affects:** `openhands-sdk` / `openhands-agent-server` 1.11.5

**Symptom.** While `conversation.run()` is executing, `conversation.conversation_stats`
returns a `ConversationStats` whose combined metrics are all zero, even after several LLM
completions have landed. The correct cumulative totals only appear once the turn ends. The
SDK's own visualizer shows the same thing on every `Agent Action` block:

```
Tokens: ↑ input 0 • cache hit N/A • ↓ output 0 • $ 0.00
```

This is not a rendering bug — the visualizer reads the same `conversation_stats` property
that everything else does.

**Cause.** `RemoteState._get_conversation_info()` short-circuits on its cache:

```python
def _get_conversation_info(self) -> dict:
    with self._lock:
        if self._cached_state is not None:
            return self._cached_state          # always wins once populated
        resp = _send_request(self._client, "GET", f"/api/conversations/{id}")
        ...
```

Once the websocket subscription delivers its first `ConversationStateUpdateEvent`,
`_cached_state` is never `None` again, so `stats` is served from cache forever. The cache is
mutated only by `update_state_from_event`, so mid-turn freshness depends entirely on the
server's stats streaming (`EventService._setup_stats_streaming` →
`ConversationStateUpdateEvent(key="stats", ...)`, fired from `Telemetry.on_response` after
each completion). Those events do not arrive in practice, so the cache keeps its stale zeros
for the whole turn.

One confirmed cause is lazy LLM registration: `LLMRegistry.add()` creates a
`RegistryEvent` that revalidates the LLM, replacing telemetry and dropping the
callbacks attached at service start. The runtime patch in
`sciencehands.openhands_patches` preserves both completion-log and stats callbacks
across registration. The agent-server image must contain that patch.
The REST-refresh workaround below is retained as a fallback for stale caches.

Worth noting: `run()`'s fallback loop calls `_poll_status_once()` about once per second, which
does `GET /api/conversations/<id>` and returns only `info.get("execution_status")`. Since
`ConversationInfo` extends `ConversationState`, that response body already contains live
`stats` — it is fetched and discarded on every poll.

**A second, related trap.** `Metrics` has a model validator that back-fills a zeroed
`TokenUsage` whenever `accumulated_token_usage` is absent:

```python
@model_validator(mode="after")
def initialize_accumulated_token_usage(self) -> "Metrics":
    if self.accumulated_token_usage is None:
        self.accumulated_token_usage = TokenUsage(...)  # all zeros
    return self
```

Combined with `get_combined_metrics()` starting from a bare `Metrics()`, this means
`accumulated_token_usage` is **never `None`** for any validated `Metrics`. Any staleness check
written as `if tu is None:` is dead code. Check for *emptiness* instead.

**Our workaround.** `_log_token_usage` in `sciencehands/app/base_runner.py` detects stale usage
while a conversation thread is active and forces the cache to repopulate from REST:

```python
state = getattr(conversation, "_state", None)
if state is not None and hasattr(state, "_cached_state"):
    state._cached_state = None          # force the REST fallback path
    stats = conversation.conversation_stats
    combined, cost, tu = _extract_combined_metrics(stats)
```

This works because the REST payload (`ConversationInfo`) carries live stats. It reaches into a
private attribute, so it is fragile across SDK upgrades — `tests/app/test_mid_run_usage_snapshot.py`
(E2E, `--run-integration`) exercises the whole path and will catch a regression, and
`tests/app/test_runner_cost_usage.py` covers the zeroed-cache refresh at the unit level.

Without this, `usage.json` may not be refreshed during a turn and the daemon's aggregated view
shows `(no LLM completion yet, runner status=running)` for the entire duration of every turn —
precisely when live spend matters most.
