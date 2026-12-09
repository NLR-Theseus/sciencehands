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

ScienceHands supports four runtime roles: Co-Advisor, Co-solver, SWE agent,
and simulated research advisor. The [`ScienceHandsAgent` constructor](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/agents.py)
loads the selected identity configuration. The `create()` method then:

1. Resolves the model, token limits, prompt filename, and prompt arguments.
2. Builds the tools, MCP configuration, skill context, and condenser.
3. Registers any Co-solver sub-agents and passes the assembled configuration to
   OpenHands. OpenHands receives the prompt filename and arguments, not a
   pre-rendered prompt.

For Docker sessions, `sciencehands/agent_server_entry.py` registers the
sub-agents again inside the container because OpenHands's registry is process-local.

### Debugging unexpected agent behavior

When an agent behaves differently than expected, check configuration in this
order:

1. Role and team YAML under `sciencehands/agents/config/<role>/`. For a
   `cosolver`, an explicit runner config takes precedence. Otherwise, check the
   role config named in `_active_team.json`. If no applicable manifest entry is
   found, the runner uses `default.yaml`. If the manifest names a missing or
   invalid YAML file, it does not retry with the default.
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
   `_maybe_auto_install_team()`. If the selected variation is not already
   installed, it attempts to run `unpack_sciencehands.py` in
   `third_party/sciencehands-awesome-contrib` to copy the selected team's
   configs, prompts, skills, and MCP servers into the local checkout
   (`sciencehands/` and `thes_mcp/`).
3. The installer writes two untracked control files at the root of `sciencehands/`:
   - `_active_team.json`: records the active team, variation, role config
     filename, and installed identities.
   - `.sciencehands-awesome-contrib.json`: tracks overlay-owned files so
     switching teams or running `--restore` removes only generated files.

   The installer also writes `skills/OVERLAY_MANIFEST.json`, which records the
   selected variation, installed identities, and hashes of installed files.
4. The runner bind-mounts the local `sciencehands/` directory read-only into
   the container at `/workspace/sciencehands_overlay`, and `thes_mcp/` at
   `/workspace/sciencehands_mcp_overlay`.
5. `ScienceHandsAgent` reads YAML and skill files from the host checkout, then
   rewrites paths embedded in prompts, skills, and MCP commands to point at the
   container mounts.

Standalone `base_runner.py` launches do not install overlays. If team
installation is skipped or fails, startup can continue with existing files or
generic image resources. Check the daemon's startup log and
`sciencehands/_active_team.json` to see which variation is installed.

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

The fallback reads the source identity YAML. It does not install prompts or
skills, or apply the selected variation's overrides.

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
- **Regression tests:** `third_party/sciencehands-awesome-contrib/tests/test_unpack_sciencehands.py`,
  `tests/app/test_team_overlay_resolution.py`, and
  `tests/app/test_developer_overlay.py`.

## Context window assembly

Each agent turn is built from:

1. The rendered system prompt, shared includes, and security policy.
2. Trigger metadata (kind, repo, issue/PR/discussion number, author, URL, body).
   For issues and PRs, the runner includes the issue or PR metadata and body
   alongside the triggering message. It does not include the full comment thread.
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
  prompts/skills/MCP scripts, and GitHub resources allowed by the agent GitHub App's installation
  token (`GH_TOKEN` / `GITHUB_TOKEN`).
- **Session files:** The host runner owns the session inbox, outbox, and status
  file. It copies actions from the container's separate outbox to the host.
  Conversation storage is mounted when persistence is enabled.
- **Cannot assume access to:** unmounted host paths, other repositories not
  granted to the App, or direct pushes to a protected default branch.

### Branch protection and security caveats

- **PR-gated workflow:** agents work on `sciencehands/issue-<N>-<slug>` branches
  and open pull requests via `task_intake` and `open_or_update_pull_request`,
  which refuse to push directly to the default branch. Setup can add the Team
  Renderer App to applicable ruleset bypass lists for generated roster commits.
  It preserves any existing bypass actors. See
  [Bring your own GitHub App](github-app.md#the-team-renderer-app).
- **Keep the agent App non-admin:** For ruleset setup, the daemon prefers the
  host provisioning token (`SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN`) and can
  fall back to its App token. Keep the provisioning token out of `secrets.env`:
  the runner mounts a copy of that file in agent containers.
- **Not an OS sandbox:** `security_policy.aa.j2` and the research-tool branch
  checks are guardrails, not hard isolation. The container terminal can run any
  `git` or `gh` command permitted by the mounted token, so treat mounted
  credentials as privileged automation state.

Key code locations:
[sciencehands/agents.py](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/agents.py),
[sciencehands/app/base_runner.py](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/base_runner.py),
[sciencehands/tools/research_tools.py](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/tools/research_tools.py),
[sciencehands/app/team_protection.py](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/team_protection.py).
