# Agent Tools

## ScienceHands MCP servers for collaborative research

### GitHub research MCP Server

The research/PR tools common to active servers are defined once in `thes_mcp/shared/research_tools.py` and registered onto each server via `register_tools`.

Current shared registration (`SHARED_TOOLS`) includes:

- `task_intake`
- `open_or_update_pull_request`

**Tool ablation (experiments).** Each of those servers accepts `--ablate name1,name2` (default from `SCIENCEHANDS_ABLATE_TOOLS`) to skip registering specific tools. It is driven from the role config: an `ablate:` list on a profile is threaded into the server launch command via the `{ablate_args}` placeholder, so you can drop tools per server/profile without code changes:

```yaml
default:            # cosolver profile
  ablate: [task_intake, open_or_update_pull_request]
  mcpServers: { cosolver: *cosolver_docker }
```

### Cosolver coding + collaboration server

Server name: `cosolver`
Implementation: `thes_mcp/cosolver/mcp_server.py`

This is the primary cosolver MCP tool set (used by the `default` and `default_no_docker` profiles).

| Tool | Purpose | Typical Inputs | Side Effects / Outputs |
|---|---|---|---|
| `task_intake` | Initialize or refresh issue-scoped research context and branch setup. | required `repo`, required `research_question_or_task`, required `issue_url`, optional `domain_knowledge`, optional `branch_name` | Ensures issue-scoped config, creates/checks out `sciencehands/issue-<n>-<slug>` (or uses provided branch), writes `.sciencehands/issue_<n>/plan.md`, and initializes `.sciencehands/issue_<n>/AGENTS.md`. |
| `open_or_update_pull_request` | Push research branch and open/update one PR for that branch. | optional `title`, optional `body`, optional `issue_number` | Verifies branch discipline, pushes, and opens or updates a PR against default branch. |
| `post_issue_PR_comment` | Post progress/status/question comments on GitHub issue/PR threads. | `issue_PR_url`, `comment`, optional `username_tag` | Publishes issue/PR comments through GitHub API. |
| `message_coadvisor` | Send asynchronous status/questions to the coadvisor via outbox. | `message` | Writes outbox action for coadvisor follow-up. |

### Coadvisor coding + collaboration server

Server name: `coadvisor`
Implementation: `thes_mcp/coadvisor/delegation_mcp_server.py`

| Tool | Purpose | Typical Inputs | Side Effects / Outputs |
|---|---|---|---|
| `async_delegate_tool` | Delegate a concrete task from coadvisor to cosolver. | required `task_description`, optional `issue_url` | Writes async delegation action; if `issue_url` is omitted, creates a GitHub issue first, then delegates against that issue URL. |
| `message_cosolver` | Send asynchronous follow-up messages to cosolver for a specific issue context. | `message`, `issue_url` | Writes outbox action for cosolver with task-context issue URL. |
| `post_issue_PR_comment` | Post proactive coadvisor comments to GitHub. | `issue_PR_url`, `comment`, optional `username_tag` | Publishes status updates, clarification requests, or coordination notes on the issue/PR. |
| `post_team_discussion_comment` | Reply on the pinned "Team Roster and Discussion" thread. | `body`, optional `reply_to_comment_id` | Resolves the discussion node id (cache or GraphQL) and posts via the Discussions GraphQL API (threaded if a parent id is given). |
| `submit_team_roster_and_plan_update` | Validate updated `team.json` and `team_plan.md`, then open a PR. | `team_json` (full array), `team_plan_md` (full markdown), `change_summary`, `base_commit` (full SHA captured before reading the files) | Fetches the default branch and rejects stale team-file updates; validates roster constraints, writes both files on an isolated branch/worktree, and opens a PR against default branch. |

Team-management handlers live in `sciencehands.tools.team_management`.

Before a Co-Advisor heartbeat is delivered, the runner attempts to fast-forward a
clean default-branch checkout from origin. Local edits, a different checked-out
branch, local-only commits, divergence, or fetch failures produce an explicit
refresh-failure notice instead of resetting or switching the checkout.

After safely refreshing, capture `git rev-parse HEAD` as `base_commit`, then read
both team files and prepare the update. The submission tool compares those files
at that revision with the freshly fetched default branch. If either changed,
refresh, reread, and reconcile both files before retrying; changing only the SHA
on the old payload defeats the protection. Unrelated remote commits do not block
submission. The PR is based on the exact fetched commit that was checked.

Work-branch discovery remains a separate GitHub Actions responsibility: the render
workflow queries remote `sciencehands/issue-<N>-*` branches and writes
`plan.githubBranch` for members associated with those issues. The Co-Advisor
should retain those discovered values when reconciling active work.

### SWE-agent coding + collaboration server

Server name: `swe_agent`
Configured in: `sciencehands/agents/config/swe-agent/default.yaml`

The swe-agent profile is wired to a `swe_agent` MCP name that exposes only the
branch/PR plumbing it needs, via tool remapping:

| Tool alias in swe-agent profile | Underlying shared tool |
|---|---|
| `sciencehands_task_intake` | `task_intake` |
| `sciencehands_open_or_update_pull_request` | `open_or_update_pull_request` |

This page documents the configured runtime tools the role expects. The dedicated
`thes_mcp/swe_agent/mcp_server.py` module registers the shared implementations from
`thes_mcp/shared/research_tools.py`.

Both SWE-agent profiles pass the configured repository checkout as `PROJECT_ROOT`.
In Docker this is `/workspace/project/<repo_name>`, not the MCP server's working
directory `/workspace`. Intake and PR tools use this path for Git operations;
pointing it at `/workspace` blocks intake with `not a git repository`.

The runner renders the `swe_agent_task` trigger body under `Your task` in the
agent's initial prompt, alongside any existing issue/PR thread context. The
Co-Advisor's delegated instructions are independent of that thread and must not
be replaced by its body (which may be empty or describe different work).

The paid lifecycle test starts a live Co-Advisor, dispatches its outbox delegation
to a live SWE agent, and verifies intake, the exact committed file in a real PR,
and automatic SWE shutdown. Task instructions exist only in the delegation, not
the tracking issue; the test also checks the persisted SWE prompt and transcript.
With Docker, tmux, and `GH_TOKEN`, `LLM_API_KEY`,
`LLM_MODEL`, and `LLM_BASE_URL` configured, run:

```bash
REPO=OWNER/DISPOSABLE-TEST-REPO uv run pytest \
  tests/app/test_swe_agent_delegation_e2e.py --run-integration -s
```

This spends LLM credits. It closes the issue/PR and deletes the branch created for
the test without merging; it also stops its own sessions on failure. The timeout
defaults to 900 seconds (`SCIENCEHANDS_E2E_TIMEOUT`).

ScienceHands tools are exposed through MCP servers and routed through a shared handler registry (`sciencehands.handlers`).

## Third-Party Science MCP Servers

### Open Deep Research MCP Server

Server name: `odr`
Implementation: `thes_mcp/third_party/odr/mcp_server.py` (git submodule, [NLR-Theseus/open-deep-research](https://github.com/NLR-Theseus/open-deep-research))

This server wraps the Open Deep Research LangGraph agent as a single callable MCP tool. It runs as a subprocess and reads search/limit configuration from `config.yaml` in the submodule directory. Models and the LLM connection come from the resolved ScienceHands configuration, including identity and subagent overrides: research and final reporting use the agent model; summarization and compression use the condenser model.

For custom subagent factories, ODR settings are finalized from the returned
agent after condenser overrides are applied. A factory-provided LLM condenser
is preserved when no model override is configured; without an LLM condenser,
ODR uses the agent model for summarization and compression.

Put `LLM_API_KEY`, `LLM_BASE_URL`, and `TAVILY_API_KEY` in the deployment's
`secrets.env`, not `.env`. ODR reads `/run/secrets/secrets.env` in Docker and the
deployment's `SCIENCEHANDS_HOME/secrets.env` (default: the ScienceHands checkout)
locally (or its own `secrets.env` for standalone
use). Launcher-supplied settings take precedence. Standalone launches also require
`LLM_MODEL`; optional `LLM_CONDENSER_MODEL` defaults to it. Model aliases are routed
through ScienceHands' OpenAI-compatible proxy, including non-OpenAI models.
`OPENAI_API_KEY` and `OPENAI_BASE_URL` are neither required nor fallback values.

| Tool | Purpose | Typical Inputs | Side Effects / Outputs |
|---|---|---|---|
| `odr_conduct_deep_research` | Run a comprehensive multi-source research sweep on a topic and return a structured report. | `query` (required), optional `num_sections`, `max_iterations`, `max_researcher_iterations`, `max_concurrent_research_units`, `max_academic_search_results`, `max_results_per_source` | Returns a full Markdown research report with citations. Does not write to disk by default; the caller is responsible for persisting the output. |

It is registered in the `default` and `default_no_docker` profiles of the `cosolver` role. See `thes_mcp/third_party/odr/SETUP_FOR_SCIENCEHANDS.md` for submodule initialization, virtualenv setup, secrets, and LiteLLM routing.

**Corporate CA in Docker.** Set `CORPORATE_SSL_PATH` in your deployment's
`secrets.env` to an absolute host path, for example
`export CORPORATE_SSL_PATH="/Users/you/corporate-ca.pem"`. The runner bind-mounts
the certificate read-only at the same path inside each agent container. The file
must be readable by the container user (UID 10001); mode `0644` is suitable for a
CA-only bundle with no private keys. Missing files, directories, and relative
paths fail before container launch. Restart existing agent containers after
changing the certificate path.

ODR loads the mounted secrets file and merges the corporate CA with its public
roots in a writable, per-process temporary directory. Successful startup logs
`setting merged SSL CA bundle from ...`, not
`CORPORATE_SSL_PATH not found`. No image rebuild or Docker environment forwarding
is needed for the mount itself, but rebuild the agent-server image to pick up the
ODR temporary-bundle fix if its installed version still writes into its source
directory.

The live Docker/MCP integration test calls `conduct_deep_research` through a
running host LiteLLM proxy and asks ODR to retrieve one arXiv paper. It verifies a
successful model round trip, a nonempty report citing the paper, and an actual
PDF downloaded and parsed inside the ODR process (not an abstract-only fallback).
It makes real network/model calls and incurs model usage:

```bash
.venv/bin/python -m pytest tests/agents/test_odr_docker_ca.py --run-integration -s
```

Set `SCIENCEHANDS_AGENT_SERVER_IMAGE` to select a locally available agent-server
image containing ODR's dependencies (by default, the image set by
`DEFAULT_AGENT_SERVER_IMAGE` in `sciencehands/settings.py`). The test mounts the
checkout's ODR source read-only over the image's bundled copy, so it validates
local changes without rebuilding. The test reads the checkout's
`secrets.env` by default; `ODR_CA_TEST_SECRETS` selects another file. It passes only
the LiteLLM key and corporate CA path into the container, not unrelated credentials.
`LLM_API_KEY` (environment or secrets file) supplies the proxy key.
`CORPORATE_SSL_PATH` must point to a real,
container-readable CA bundle; `ODR_CA_TEST_CERTIFICATE` overrides it.

The proxy endpoint defaults to `http://host.docker.internal:4000/v1` and the model
to `gpt-5-mini`; override them with `ODR_CA_TEST_BASE_URL` and `ODR_CA_TEST_MODEL`.
The test disables general web search and uses ODR's academic search instead, so
no Tavily key is required. It allows up to 15 minutes for research, prints the
temporary evidence directory (report, PDF, download metadata, and server logs),
and removes its own container on completion or failure.


## HPC MCP server

Server name: `hpc`
Source implementation: `mcp/hpc/mcp_server.py` in `sciencehands-awesome-contrib`; materialized as `thes_mcp/third_party/hpc/mcp_server.py` in the ScienceHands tree by a team install (invoked by path, not as a Python import).

This MCP server exposes the NERSC Perlmutter environment to agents through the
Superfacility API (`sfapi_client`). It is the standard backend for HPC execution
in ScienceHands when the agent needs to write files, inspect job state, or submit
Slurm jobs on NERSC systems.

### What it does

- Resolves account/partition defaults and scratch-space info with
  `hpc_user_info`.
- Writes files to the remote NERSC filesystem with `hpc_write_file`.
- Checks available modules with `hpc_module_avail`.
- Submits and monitors jobs via `slurm_submit`, `slurm_status`, and
  `slurm_command`.
- Supports either the default SFAPI backend or an optional SSH backend for other
  HPC systems.

### Setup and auth

Use the same env values expected by the NERSC server:

```bash
# SFAPI key from iris.nersc.gov -> Profile -> Superfacility API Clients
SFAPI_KEY_PATH=~/.superfacility/<your_key_dir>
# OR, if the key path is a PEM file directly:
# SFAPI_CLIENT_ID=<client-id>

# Slurm defaults surfaced by hpc_user_info
NERSC_ACCOUNT=mXXXX
NERSC_PARTITION=debug
NERSC_CONSTRAINT=gpu
# NERSC_QOS=
# SFAPI_SYSTEM=perlmutter

# Optional when on a corporate network with TLS inspection / MITM certs
# CORPORATE_SSL_PATH=/path/to/corporate-ca.pem
```

`sciencehands init` can configure the SFAPI credentials directory and the Slurm
defaults. The default backend is `sfapi` and the default system is
`perlmutter`; the wizard suggests partition `debug` and constraint `gpu` for
SFAPI setup. Enter `-` to leave either unset, or choose values for your site.
The template's HPC entries are commented out so copying it does not enable
credentials that are absent from the host.

The directory should contain `clientid.txt` and `priv_key.pem`, as generated by
the Iris portal. The server also supports a PEM file with a separately configured
`SFAPI_CLIENT_ID`; configure that alternative manually in `secrets.env`.

### SSL / corporate CA note

If the environment sits behind a corporate proxy or enterprise TLS inspection,
`sfapi_client` may fail with `CERTIFICATE_VERIFY_FAILED` or an
`SSLCertVerificationError`. In that case, export `CORPORATE_SSL_PATH` to your
company CA bundle and the server will merge it with Python’s default CA roots
before creating the SFAPI client. This is the fix for the common
`corporate-ca.pem` issue.

### Available tools

| Tool | Purpose | Typical Inputs |
|---|---|---|
| `hpc_user_info` | Resolve user information, `$SCRATCH`, and Slurm defaults. | no input, or a request to inspect the active account/site. |
| `hpc_module_avail` | Query modules available on the target system. | a module keyword or partial name. |
| `hpc_write_file` | Write files to the remote NERSC filesystem. | remote target path and payload content. |
| `slurm_submit` | Submit a Slurm job script. | path to the job script on the remote system. |
| `slurm_status` | Poll the status of a submitted Slurm job. | job ID or a request to inspect the current status. |
| `slurm_command` | Run a quick remote shell command such as `squeue`, `sacct`, or `tail`. | shell command string to run on the login node. |
