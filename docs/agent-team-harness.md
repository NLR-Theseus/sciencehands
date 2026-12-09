# Agent Teams and Configuration

## Overview 

The ScienceHands meta-harness and default coding agent harness, OpenHands, 
are both open-source and configurable. We provide a default in-repo agent team suitable
for getting started with computational data-driven research; thus, only read
on if you want to learn more about how to fully customize an agent team for 
your scientific domain.


ScienceHands has a hybrid, hierarchical agent team architecture:

- 1 orchestrator, the Co-Advisor agent
- Multiple role-based agent team members, dynamically recruited and given asynchronously delegated tasks by the Co-Advisor
- Short-lived software engineering agents for quick tasks, not considered part of the persistent agent team
- Sub-agents, given synchronously (blocking) delegated tasks by role-based agents


| Role | Session scope | Max concurrent sessions per repository | Purpose |
| --- | --- | --- | --- |
| `coadvisor` | One session per repository | 1 | Coordinates the team, delegates work, and maintains the roster and plan |
| `cosolver` | One session per repository issue | `max_cosolvers` in the Co-Advisor config | Executes scientific and coding tasks, with optional generic or specialist sub-agents |
| `swe-agent` | One short-lived session per task | `max_swe_agents` in the Co-Advisor config (`0` disables SWE delegation) | Handles small, non-scientific software-engineering tasks and exits |

The role controls routing and session lifetime; a YAML config controls
prompts, tools, MCP servers, skills, models, and sub-agents:

- The **coadvisor** handles repository-level GitHub triggers and periodic
  heartbeats to keep the roster and plan in sync.
- Each delegated issue gets a persistent **cosolver** session that receives
  follow-up messages in its inbox without restarting.
- A delegated **swe-agent** runs once for its task and opens a pull request.

Recruitable cosolver roles in the default team:

- `data_analysis_agent` for scientific data analysis & statistics
- `literature_agent` for literature-oriented work (e.g., deep research)
- `computational_scientist_agent` for computational and HPC execution support
- `reviewer_agent` for independent review

## Team Overlay

ScienceHands separates the agent team meta-harness from the scientific content that the
harness loads. The meta-harness is the reusable coding and collaboration runtime:
it starts agent sessions, builds prompts, manages OpenHands conversations,
routes messages, and provides the shared GitHub workflow. A **team overlay** supplies
the science layer: role configurations, identity prompts, skills, and MCP
servers which define an agent team capable of executing your custom scientific workflows.

This separation lets the same ScienceHands runtime execute different teams
without turning every team experiment into a fork of the main repository. The
authoritative overlay repository is the `third_party/sciencehands-awesome-contrib`
submodule. For how overlays are mounted and resolved inside containers, see
[Team overlay resolution](agent-assembly.md#team-overlay-resolution).

### Changing the selected team

In a ScienceHands source checkout, `sciencehands init` installs the configured
team (default: `SH_DEFAULT_TEAM_1`). Other teams
come from the
[sciencehands-awesome-contrib](https://github.com/NLR-Theseus/sciencehands-awesome-contrib)
submodule, for example `SH_CFD_TEAM_0` for computational fluid dynamics. To use
one, set it in `~/.config/sciencehands/.env` and restart `sciencehands start`;
the daemon attempts installation if the selected variation is not already installed:

```bash
SCIENCEHANDS_TEAM='SH_CFD_TEAM_0'
```

`SH_CFD_TEAM_1` is a leaner variation of the same team. A team can need more
than the default: models of its own in the LiteLLM proxy, or an HPC connection
for its simulations. The contrib repository's README describes its teams.


## Agent profiles, identities, and team variations

The built-in `cosolver` agent profile provides the standard coding agent setup: the base
prompt, OpenHands tools, shared MCP tools, communication tools, and a
delegation mechanism. 

The runner uses one Co-solver role YAML as its base: the selected team's role
config, or the built-in config when no team role config is selected. It does
not merge the two files.

An identity class is a recruitable scientific capability (for example
`literature_agent`) for a coding agent. A YAML file can override or extend the base profile with
a specialist prompt, skill directory, model, condenser model, OpenHands tools,
or MCP servers. The team manifest selects which identity classes can be recruited.

The important distinction is:

- A **team role config** defines the worker profile and its nested sub-agents
  (e.g., `sciencehands/agents/config/cosolver/default_team.yaml`), not the roster.
- An agent **identity class** describes the configuration and scientific guidance for
  one kind of specialist (e.g., `sciencehands/agents/config/cosolver/literature_agent.yaml`).
- A **variation** selects an identity subset and optional overrides for a team. (e.g., `SH_DEFAULT_TEAM_1`).

??? note "Team manifests"

    A contributed team is described by an `agent_teams/<team>/team_config.yaml`
    manifest in `third_party/sciencehands-awesome-contrib`. It is the composition
    boundary between the overlay repository and the ScienceHands package, and
    declares:

    | Manifest field | Meaning |
    | --- | --- |
    | `role` | The ScienceHands role being extended, currently `cosolver` for the contributed teams |
    | `role_config` | The named role YAML installed alongside the built-in `default.yaml` |
    | `identity_classes` | Specialist YAML and prompt sources |
    | `skill_packs` | Domain skill trees copied as a unit, with optional domain-specific common skills |
    | `skills` | Individual skills copied into the target package |
    | `prompts` | Team-level prompt templates used by the role config |
    | `mcp_servers` | Standalone MCP source trees copied into `thes_mcp/` |
    | `variations` | Named identity subsets and per-identity overrides |

    The installer does not replace the built-in `default.yaml`. For example, the
    CFD role config is installed as `sciencehands/agents/config/cosolver/cfd.yaml`.
    If you edit the manifest or source files for the same variation, reinstall
    it before restarting the affected session. A restart alone does not recopy
    those files. Use `--restore` to remove generated
    overlay files without touching built-in files.


## Configuring individual agents: YAML

Use a variation to select which identities to install. Its per-identity
overrides support `skills_dir` and `prompt`. To change a model, condenser,
tool list, or MCP server, edit the role or identity YAML instead.

### Configuration changes users can make

YAML is the right place to:

- Set an agent or condenser's LLM model
- Choose prompt files and shared prompt includes.
- Select or replace packaged skill roots.
- Enable, remove, or configure supported OpenHands tools.
- Select MCP servers, timeouts, and command arguments.
- Tune coadvisor capacity and heartbeat cadence.
- Define cosolver sub-agents and their per-agent overrides.

YAML is not sufficient by itself to:

- Add a new role or session-routing policy.
- Implement a new OpenHands tool or MCP handler.
- Change trigger parsing, inbox/outbox lifecycle, or branch protection logic.
- Make a host path available inside a container.
- Materialize a new contributed MCP server without updating its team manifest.

For *how* ScienceHands materializes overlays, maps host vs. container paths, and
resolves identity classes at runtime, see
[Team overlay resolution](agent-assembly.md#team-overlay-resolution).

ScienceHands agent YAML files live under
`sciencehands/agents/config/<role>/`. The built-in files are:

| File | Purpose |
| --- | --- |
| `coadvisor/default.yaml` | Repository-level orchestration, delegation, and team-management heartbeat |
| `cosolver/default.yaml` | Issue-level scientific execution and delegated specialist configuration |
| `swe-agent/default.yaml` | Ephemeral software-engineering worker |
| `simulated_research_advisor/*.yaml` | Benchmark and simulation profiles with selectable personas (Experimental)|

Team overlays add named role configs beside these built-in files. For example,
the CFD overlay installs `cosolver/cfd.yaml`; it does not overwrite
`cosolver/default.yaml`. `--execution-environment` selects a section of the role
YAML. The standard runner uses Docker; selecting `default_no_docker` does not
switch it to local execution.

### Role identity

The requested role selects the config directory. Keep the YAML `role` consistent
with it; changing that field does not change the runner's role. To create a
different runtime role, add the corresponding Python routing and lifecycle behavior.

### Shared YAML anchors

The `shared: &shared` mapping is a YAML anchor used to avoid repeating common
settings across execution environments. A profile can merge it with
`<<: *shared`, then override environment-specific fields. This is ordinary YAML
inheritance at load time; it is not a second runtime profile.

Users can change shared values when the change should apply to every execution
environment in that file. Keep Docker and non-Docker command differences in
their separate server definitions instead of embedding environment conditionals
in the shared mapping.

### Model and condenser settings

`model` selects the LiteLLM alias for the working agent and
`condenser_model` selects the alias used to summarize conversation history.
`condenser_prompt` optionally overrides the Jinja2 prompt template rendered by
`ScienceHandsSummarizingCondenser` (resolved under
`sciencehands/agents/prompts/<role>/` by default, or falling back to the
OpenHands SDK's built-in `summarizing_prompt.j2` when omitted):

```yaml
shared: &shared
  model: litellm_proxy/gpt-5.4
  condenser_model: litellm_proxy/gpt-5-mini
  # condenser_prompt: summarizing_prompt.aa.j2
```

All three fields are optional. When omitted, the working model inherits
`LLM_MODEL`; the condenser inherits the effective working model, and
`condenser_prompt` defaults to the OpenHands SDK's built-in summarizing prompt.
A named identity can override the top-level agent's model and condenser
settings. For a delegated sub-agent that needs a specific condenser model or
prompt, set `condenser_model` or `condenser_prompt` on the child entry. Do not
rely on it inheriting the parent's condenser settings.

Use non-empty strings without surrounding whitespace. Omit a field to inherit;
do not set it to YAML `null`.

### Completion-token caps

`max_output_tokens` limits each completion by the working agent. The condenser
keeps that limit when it uses the same model, unless you override it with
`condenser_max_output_tokens`. If it uses a different model, set
`condenser_max_output_tokens` explicitly to guarantee a limit:

```yaml
shared: &shared
  max_output_tokens: 32000
  condenser_max_output_tokens: 8000
```

Both settings are optional positive integers and may be set on identity classes
and sub-agent entries. For a custom proxy alias with no LiteLLM model info, set
the desired limits explicitly.

### Stuck detection

`stuck_detection` is a top-level role key (not a profile key) controlling the
OpenHands SDK's stuck detector, which aborts a conversation stuck in repeated
action/observation cycles or an agent monologue of repeated messages:

Defaults to `true`. Must be a YAML boolean — a quoted `"false"` is rejected
rather than silently read as enabled.

Disable (not advised) with:

```yaml
role: coadvisor
stuck_detection: false
```

### `system_prompt`

The `system_prompt` mapping selects the role prompt and supplies named include
files:

```yaml
system_prompt:
  filename: system_prompt.aa.j2
  kwargs:
    coding_filename: coding.aa.j2
    communication_filename: communication.aa.j2
    version_control_filename: version_control.aa.j2
```

`filename` is resolved under the role's prompt directory. Most string values in
`kwargs` refer to shared prompt files. `persona_filename` is an exception: it
refers to a file in `agents/prompts/<role>/personas/`. A `*_filename` key has no effect unless the selected
Jinja prompt actually includes it, usually with a guarded include.

The runner also injects `security_policy_filename` when it is not configured.
The security policy is prompt guidance, not an operating-system sandbox.
Users can select existing prompt files and add include kwargs. Adding a new
runtime context source requires changes to prompt assembly code, not YAML alone.

### `skills_dir`

`skills_dir` paths are relative to the ScienceHands package. The accepted form
depends on where you set it:

- **Execution profile:** Use a nonempty list for custom skill roots. An empty
  list or a single string falls back to `skills/<role>`.
- **Identity class:** A string or list replaces the profile's roots; `[]`
  disables skills for that identity.
- **Nested sub-agent:** Use one path, or omit it for no skills. The child does
  not inherit its parent's skills.

Users can point a role or identity at an existing packaged skill root. To add a
new skill, place a `SKILL.md` tree in `sciencehands-awesome-contrib` and declare
it under `skills` or `skill_packs` in the team's `team_config.yaml`.

### `openhands_tools`

`openhands_tools` is a list of built-in OpenHands tools, for example:

```yaml
openhands_tools:
  - name: terminal
  - name: file_editor
  - name: delegate
```

The list controls the tools available to the top-level agent. An identity class
that defines its own list replaces the execution profile's list, allowing a
specialist to omit tools such as `delegate`. Tool names must be supported by
the installed OpenHands SDK. Adding a new tool implementation requires Python
registration and is not accomplished by YAML alone.

### `mcpServers`

`mcpServers` configures how to launch each server. A server entry normally
contains `command`, `args`, and `timeout`:

```yaml
mcpServers:
  example:
    command: bash
    args:
      - -lc
      - python -u -m package.mcp_server {ablate_args}
    timeout: 300
```

Supported placeholders currently include `{project_root}`, `{workspace_root}`,
`{agent_name}`, `{package_root}`, `{mcp_root}`, `{identity}`, `{gh_token}`, and
`{ablate_args}` where the selected runtime provides them. `{mcp_root}` is the
`thes_mcp/` directory that team installs copy MCP servers into, as the
agent-server sees it; launch a team's MCP server script as
`{mcp_root}/third_party/<name>/mcp_server.py`, not through `{package_root}`.
Unknown placeholders are intentionally preserved for later layers. Quote values
that can contain spaces or shell metacharacters.

Top-level profiles receive the servers declared by their selected execution
environment. Delegated sub-agents do not inherit the role-level MCP mapping.
Omit `mcpServers` or use `{}` for a child with no MCP servers; otherwise,
supply a mapping of the servers it needs. Identity-class `mcpServers` entries are merged into the effective
agent configuration.

The server registers the tools it exposes. To add a handler, register it with
the server; a YAML rename mapping is not needed. For servers that support
`--ablate`, the role YAML can disable individual tools.
Adding a standalone contributed server also requires declaring it under
`mcp_servers` in the team manifest so it is materialized into `thes_mcp/`.

### Role-level runtime controls

The `coadvisor` role config contains controls consumed directly by the daemon:

| Field | User-configurable behavior |
| --- | --- |
| `max_cosolvers` | Maximum concurrent live cosolver sessions allowed per repository |
| `max_swe_agents` | Cap for ephemeral SWE-agent delegation; `0` disables it |
| `heartbeat_static_interval_hours` | Fixed interval between heartbeats after the first beat |
| `heartbeat_body_template` | Packaged heartbeat prompt; defaults to `team_management_heartbeat.aa.j2` |
| `time_to_first_heartbeat_minutes` | Delay before the first heartbeat |

### Nested sub-agents: `<role>_subagents`

The built-in cosolver and contributed default-team configs explicitly register a
general-purpose sub-agent named `default`. 
It uses `default_worker.aa.j2`, terminal, file editor, and task tracker, with no
MCP servers or inherited parent skills. Sub-agent `system_prompt` values are
template filenames, not inline prompt text.

To declare a specialist sub-agent for a cosolver, they are declared under a role-derived list key, such as
`cosolver_subagents`:

```yaml
cosolver_subagents:
  - name: specialist
    description: Focused scientific capability
    system_prompt: specialist_prompt.j2
    model: litellm_proxy/gpt-5-mini
    condenser_model: litellm_proxy/gpt-5-mini
    skills_dir: skills/specialist
    mcpServers: {}
```

Each child entry requires a unique `name` and a `system_prompt` key.
`description`, `model`, `condenser_model`, `skills_dir`, and `mcpServers` are
optional. If `mcpServers` is omitted or empty, the child has no MCP servers.

For contributed teams, prefer declaring team specialists in the team role
config under `sciencehands-awesome-contrib/agent_teams/<team>/configs/` rather
than adding domain-specific entries to the built-in cosolver profile.

## In-Repo Memory System

Agent memory is stored as plain Markdown files inside the target repository under `.sciencehands/` so it is reviewable in PRs and persists across sessions:

- **Per-issue working memory (`AGENTS.md` and `plan.md`):** When a cosolver starts an issue, `task_intake` creates `.sciencehands/<identity>/issue_<N>/AGENTS.md` and `plan.md` (or `.sciencehands/issue_<N>/` for a generic cosolver). The agent updates `plan.md` and records issue-specific findings, failed attempts, and working notes in `AGENTS.md` as it works.
- **Per-role, cross-issue memory (`memory.md`):** Named team identities also maintain a shared `.sciencehands/<identity>/memory.md` that persists across issues. `task_intake` reads this file and returns it to the agent as `role_memory` at the start of every new issue. Before opening its final PR, the agent calls `graduate_memory` to distill reusable lessons into `.sciencehands/<identity>/memory.md` and commits the update with the PR so future tasks inherit it.
