# Agent Assembly

This page explains how ScienceHands builds, mounts, and limits individual agents
using the OpenHands coding agent harness. For configuring teams and editing
agent YAML files, see [Agent Teams and Configuration](agent-team-harness.md).
For how the daemon polls GitHub and manages long-lived sessions, see
[App internals](app-internals.md).

## How an agent is built

ScienceHands splits agent setup into two repositories:

- **`sciencehands`** provides the shared runtime: session management, prompt
  assembly, GitHub workflows, and OpenHands integration.
- **`third_party/sciencehands-awesome-contrib`** provides domain-specific team
  content: role configs, specialist identity classes, prompts, skills, and
  contributed MCP servers.

When an agent starts, `ScienceHandsAgent.create(...)` in
[sciencehands/agents.py](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/agents.py)
assembles it in order:

1. Validate the role (`coadvisor`, `cosolver`, or `swe-agent`), execution
   environment (`default` for Docker, `default_no_docker` locally), and active
   YAML config.
2. Render the base Jinja system prompt and any shared prompt includes.
3. Inject the shared security policy (`security_policy.aa.j2`) if the profile
   does not set one.
4. Build the OpenHands tool list (`openhands_tools`) and MCP server configs,
   substituting runtime placeholders (`{project_root}`, `{package_root}`,
   `{mcp_root}`, `{ablate_args}`).
5. Load skills from `skills_dir`.
6. Apply any identity-class overrides (model, condenser model, prompt, skills,
   tools, or MCP servers) and attach the summarizing condenser.
7. For `cosolver`, register delegated sub-agents declared in
   `cosolver_subagents`.

For Docker sessions, `sciencehands/agent_server_entry.py` repeats step 7 inside
the container because OpenHands's sub-agent registry is process-local.

### Debugging unexpected agent behavior

When an agent behaves differently than expected, check configuration in this
order:

1. Role and team YAML under `sciencehands/agents/config/<role>/` (for
   `cosolver`, `_active_team.json` picks the installed team config; if missing
   or invalid, it falls back to `default.yaml`).
2. Prompt templates under `sciencehands/agents/prompts/`.
3. Tools, MCP servers, and skills declared in the active YAML.
4. Assembly code in `sciencehands/agents.py`, `sciencehands/mcp_config.py`, and
   `sciencehands/app/base_runner.py`.
5. Environment settings (`SCIENCEHANDS_TEAM`, model aliases, GitHub
   credentials).

## Team overlay resolution

### How Developer overlay mode works

Docker images are always generic — `bash docker/build.sh` never bakes a team
into the image. Instead, ScienceHands selects and mounts a team at runtime:

1. `SCIENCEHANDS_TEAM` names a variation ID (for example `SH_DEFAULT_TEAM_1` or
   `SH_CFD_TEAM_0`).
2. At daemon startup, `sciencehands/app/app.py` calls
   `_maybe_auto_install_team()`, which runs `unpack_sciencehands.py` in
   `third_party/sciencehands-awesome-contrib` to copy the selected team's
   configs, prompts, skills, and MCP servers into the local checkout
   (`sciencehands/` and `thes_mcp/`).
3. The installer writes two untracked metadata files into `sciencehands/`:
   - `_active_team.json`: records the active team, variation, role config
     filename, and installed identities.
   - `.sciencehands-awesome-contrib.json`: tracks overlay-owned files so
     switching teams or running `--restore` removes only generated files.
4. The runner bind-mounts the local `sciencehands/` directory read-only into
   the container at `/workspace/sciencehands_overlay`, and `thes_mcp/` at
   `/workspace/sciencehands_mcp_overlay`.
5. `ScienceHandsAgent` reads YAML and skill files from the host checkout, then
   rewrites paths embedded in prompts, skills, and MCP commands to point at the
   container mounts.

Standalone `base_runner.py` launches do not install overlays; the daemon must
have installed the team first. `_developer_overlay_resources()` checks that the
runner points at a real checkout (not a session directory under
`~/.sciencehands_runs`) and treats a requested team that cannot be installed or
mounted as a configuration error.

### Path roots

Keep these five paths distinct when working on agent construction or runners:

| Name | What it points to |
| --- | --- |
| `project_root` | Target git repo the agent works on (`/workspace/project/<repo>` in Docker, or a host path locally). |
| `host_root` | `sciencehands/` directory on the machine running the current Python process. Used to open YAML, prompt, and skill files. |
| `package_root` | `sciencehands/` path as seen inside the agent-server container (`/workspace/sciencehands_overlay` for team runs, `/tmp/sciencehands/sciencehands` for generic runs). Used in prompts, skill metadata, and MCP args. |
| `docker_volume` | Constructor argument that sets the container-visible `package_root` override (not a host read path). |
| `mcp_root` (`{mcp_root}`) | `thes_mcp/` directory paired with `package_root` (`/workspace/sciencehands_mcp_overlay` in overlay runs, `<checkout>/thes_mcp` locally, `/tmp/sciencehands/thes_mcp` in the generic image). |

In local runs, `host_root == package_root`. Inside the container, the
entrypoint prefers `/workspace/sciencehands_overlay` when mounted.

### Identity-class lookup

`ScienceHandsAgent` looks up an identity-class YAML in two steps:

1. `host_root/agents/config/<role>/<identity_class>.yaml` (the installed active
   overlay).
2. Fallback: `third_party/sciencehands-awesome-contrib/agent_teams/*` if the
   overlay has not been installed yet. If more than one team defines the same
   identity class and `SCIENCEHANDS_TEAM` does not disambiguate it, lookup
   fails instead of guessing.

### Overlay troubleshooting

- **Never read `/workspace/sciencehands_overlay` on the host** — it only exists
  inside the container.
- **Wrong role config loaded:** check `sciencehands/_active_team.json` on the
  host and at `/workspace/sciencehands_overlay/_active_team.json` inside the
  container.
- **Identity-class `FileNotFoundError`:** verify the YAML exists under
  `sciencehands/agents/config/cosolver/` or
  `third_party/sciencehands-awesome-contrib/agent_teams/<team>/configs/`.
- **Host paths showing up inside Docker prompts or skills:** check for a
  missing `host_root` → `package_root` rewrite.
- **Regression tests:** `tests/test_unpack_sciencehands.py`,
  `tests/app/test_team_overlay_resolution.py`, and
  `tests/app/test_developer_overlay.py`.

## Context window assembly

Each agent turn is built from:

1. The rendered system prompt, shared includes, and security policy.
2. Trigger metadata (kind, repo, issue/PR/discussion number, author, URL, body)
   plus the current GitHub issue or PR thread when applicable, assembled by
   `build_GitHub_trigger_prompt` in `sciencehands/app/base_runner.py`.
3. Prior conversation history, kept within budget by the OpenHands summarizing
   condenser (`sciencehands/agents.py`).
4. Tool outputs from the terminal, file editor, and MCP servers.

## Permissions and boundaries

ScienceHands separates **what an agent is configured to call** (its YAML
`openhands_tools`, `mcpServers`, `skills_dir`, and `ablate` list) from **what
the environment lets it do** (container mounts and GitHub token permissions).
Having a tool configured does not grant permission if the token or mount does
not allow the action.

### Container and GitHub access

- **Can access:** the cloned target repo under `/workspace/project`, mounted
  prompts/skills/MCP scripts, its own session inbox/outbox/status/conversation
  files, and GitHub resources allowed by the agent GitHub App's installation
  token (`GH_TOKEN` / `GITHUB_TOKEN`).
- **Cannot assume access to:** unmounted host paths, other repositories not
  granted to the App, or direct pushes to a protected default branch.

### Branch protection and security caveats

- **PR-gated workflow:** agents work on `sciencehands/issue-<N>-<slug>` branches
  and open pull requests via `task_intake` and `open_or_update_pull_request`,
  which refuse to push directly to the default branch. Only the dedicated Team
  Renderer GitHub App bypasses branch protection (for generated `TEAM.md` /
  `team.json` / `team_plan.md` commits). See
  [Bring your own GitHub App](github-app.md#the-team-renderer-app).
- **Keep the agent App non-admin:** admin-only operations (setting renderer
  secrets, configuring ruleset bypasses) use
  `SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN` on the host, which is never
  mounted into agent containers.
- **Not an OS sandbox:** `security_policy.aa.j2` and the research-tool branch
  checks are guardrails, not hard isolation. The container terminal can run any
  `git` or `gh` command permitted by the mounted token, so treat mounted
  credentials as privileged automation state.

Key code locations:
[sciencehands/agents.py](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/agents.py),
[sciencehands/app/base_runner.py](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/base_runner.py),
[sciencehands/tools/research_tools.py](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/tools/research_tools.py),
[sciencehands/app/team_protection.py](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/team_protection.py).
