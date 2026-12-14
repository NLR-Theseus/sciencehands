# ScienceHands Platform Overview

## Core modules

At a high level, `sciencehands start` launches a repository-scoped daemon (`app/app.py`) that polls GitHub using a rotating GitHub App token, filters and routes triggers into session inboxes, and lets per-session runners (`app/base_runner.py`) drive Dockerized OpenHands agents and bridge their outbox actions back to GitHub.

### CLI, settings, and setup

| Module | What it does |
| --- | --- |
| `sciencehands.cli` | `sciencehands` entry point (`start`, `init`, `doctor`, `status`, `pause`, `stop`, `resume`, `reset-*`, `github-app`, `viewer`) |
| `sciencehands.settings` | Central registry of `SCIENCEHANDS_*` / `LLM_*` settings, file precedence, and numeric validation |
| `sciencehands.setup_wizard`, `sciencehands.health`, `sciencehands.init_team` | Interactive `sciencehands init` setup, `doctor` health checks, and default team overlay installation |
| `sciencehands.launch` | Host preflight checks (`tmux`, Docker) and launching the daemon (plus optional simulated advisor) |

### Daemon and GitHub runtime (`sciencehands/app/`)

| Module | What it does |
| --- | --- |
| `app.app` | Main poll loop: watches GitHub issues, PRs, comments, and the Team Discussion, fires heartbeats, routes triggers, and dispatches outbox actions |
| `app.gh_app_auth`, `sciencehands.github`, `sciencehands.github_host` | Mints and rotates hourly GitHub App installation tokens into a mounted auth directory; handles `github.com` and GitHub Enterprise Server routing |
| `app.trigger_access`, `app.trigger_rate_limit` | Enforces `SCIENCEHANDS_TRIGGER_MIN_ASSOCIATION` and per-user trigger rate limits |
| `app.session_manager`, `app.control` | Tracks per-repo/per-issue sessions (`sessions.json`), manages `tmux`/Docker lifecycles, handles `pause`/`stop`/`resume` holds, and spools triggers while held |
| `app.base_runner` | Runs one agent session in `tmux`: starts/attaches to its Docker agent-server container, injects inbox triggers into OpenHands, bridges container outbox files, and writes `usage.json` |
| `app.actions` | Executes outbox actions written by agents (`launch_cosolver`, `launch_swe_agent`, `message_coadvisor`, `message_cosolver`) |
| `app.transcript`, `app.cost_tracker`, `app.recovery_notifications` | Maintains live `sciencehands-transcript` GitHub issues, heartbeat cost-tracker comments, and recovery notices when the Co-Advisor stalls or errors |
| `app.team_setup`, `app.team_protection`, `app.reset_repo` | Installs the team-render workflow via a setup PR, adds the Team Renderer App to PR-ruleset bypass lists, and implements `sciencehands reset-repo` |

### Agent assembly, tools, and UI

| Module | What it does |
| --- | --- |
| `sciencehands.agents`, `sciencehands.mcp_config` | Builds OpenHands agents from role/identity YAML and active team overlays, substituting `{project_root}` / `{package_root}` / `{mcp_root}` placeholders |
| `sciencehands.agent_server_entry`, `sciencehands.openhands_patches` | Registers cosolver sub-agents inside the Docker container and applies runtime OpenHands SDK patches (telemetry, ODR usage, runtime status) |
| `sciencehands.handlers`, `sciencehands.tools.*` | Python handlers behind the MCP servers: `research_tools` (branches/PRs), `communication` (inbox/outbox messaging), and `team_management` (roster/plan/discussion) |
| `sciencehands.team.scaffold` | GitHub Action (`render_team.yaml`) and scripts copied into target repos to render `TEAM.md` and sync the pinned Team Discussion |
| `sciencehands.viewer` | Local web UI (`sciencehands viewer`) for inspecting live sessions, timelines, and redacted per-step LLM captures |

## Local agent team viewer

Inspect live sessions or benchmark archives from `~/.sciencehands_runs/` in a
local web UI:

```bash
sciencehands viewer --port 8765
sciencehands viewer --archive-root <results-dir>/<benchmark> --port 8765
# python -m sciencehands.viewer --port 8765 also works
```

Open `http://127.0.0.1:8765` (you can also pass a benchmark directory with
`--run-root`; task archives are detected by their `result.json` files).

<video src="../assets/screenshots/viewer.mp4" autoplay loop muted playsinline controls width="100%" aria-label="Starting sciencehands viewer, opening it in the browser, and opening one session's triggers"></video>

- The index lists every session (skipping directories without a persisted conversation) with its role, repo, model, trigger count, and
  cost, refreshing every 3 seconds without losing scroll position or expanded
  entries.
- Each session page shows the system prompt, redacted config (`meta.json`),
  trigger prompts, size stats, and a collapsible timeline of messages, actions,
  and observations. Use `/search?q=` to search across prompts and the diff form
  to compare two prompts.
- JSON endpoints are available at `/api/sessions` and
  `/api/session/<session_id>`.
- The server binds to loopback only and scrubs credentials (certain sensitive values may still remain in prompts), and prompts still
  contain private repository content — do not expose it.

## Running docs locally

To preview the documentation site locally with Zensical:

1. Install the `docs` dependency group (`zensical` and `mkdocstrings-python`)
   and activate the environment:

   ```bash
   uv sync --group docs
   source .venv/bin/activate
   ```

2. Start the local server and open `http://localhost:8000`:

   ```bash
   zensical serve
   ```

Before opening a PR that edits docs, run the same build and link check CI runs
(`.github/workflows/docs.yml`):

```bash
zensical build --clean
python scripts/ci/check_docs_links.py site
```

`check_docs_links.py` catches broken page/heading links and relative links to
files outside `docs/` (link to source files using their full GitHub URL
instead). GitHub Pages deployment runs only when the repository variable
`DOCS_DEPLOY` is `true` and Pages is set to "GitHub Actions".

## Where to read next:

- [App internals](app-internals.md) — daemon poll loop, session layout, control plane, inbox/outbox protocol, and cost accounting.
- [Agent Assembly](agent-assembly.md) — how agents are built, how team overlays are mounted and resolved, and runtime permissions.
- [Agent Teams and Configuration](agent-team-harness.md) — team manifests, selecting contributed teams (default `SH_DEFAULT_TEAM_1`), and the agent YAML reference.
- [Tools & MCP servers](tools.md) — Open Deep Research and HPC MCP tools.