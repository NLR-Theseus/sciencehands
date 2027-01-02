## Agent Roles and Session Scopes

There are 3 **role types** in ScienceHands which distinguish between purpose, routing, and session lifetimes.

|   Role  | Session scope | Max concurrent sessions per repository | Purpose |
| --- | --- | --- | --- |
| `coadvisor` | One session per repository | 1 | Coordinates the team, delegates work, and maintains the roster and plan |
| `cosolver` | One session per repository issue | `max_cosolvers` in the Co-Advisor config | Executes scientific and coding tasks, with optional generic or specialist sub-agents |
| `swe-agent` | One short-lived session per task | `max_swe_agents` in the Co-Advisor config (`0` disables SWE delegation) | Handles small, non-scientific software-engineering tasks and exits |


- The **coadvisor** handles repository-level GitHub triggers and periodic
  heartbeats to keep the roster and plan in sync.
- Each delegated issue gets a persistent **cosolver** session that receives
  follow-up messages in its inbox without restarting. An agent team has
  different **cosolver classes**, such as a `literature_agent` or `computational_scientist_agent`,
  each with specialized capabilities.
  The responsibility of each cosolver is usually indicated by its **name** on the team, 
  e.g., `MaterialsDiscoveryLiteratureAgent`, assigned to it by the Co-Advisor.
- A delegated **swe-agent** runs once for its task and opens a pull request.

## Customization: Team overlay system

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

Agent team selection is set by the `SCIENCEHANDS_TEAM` environment variable.

```bash
SCIENCEHANDS_TEAM='SH_DEFAULT_TEAM_1'
```

In a ScienceHands source checkout, `sciencehands init` installs the configured
team (default: `SH_DEFAULT_TEAM_1`). Other teams
come from the
[sciencehands-awesome-contrib](https://github.com/NLR-Theseus/sciencehands-awesome-contrib)
submodule, for example `SH_CFD_TEAM_0` for computational fluid dynamics. 

Change the team by editing the variable (e.g., in `~/.config/sciencehands/.env`) and restart `sciencehands start`;
the daemon attempts installation if the selected variation is not already installed.

## Configuring the agent team

Agents in ScienceHands are assembled by combining system prompts, MCP servers, skills, and more.
Users configure agent teams through YAML configs.

### Quickstart: Create a custom agent team 

Have your favorite coding assistant (e.g., Claude Code or Codex)  use the [add-your-agent](https://github.com/NLR-Theseus/sciencehands-awesome-contrib/blob/main/add-your-agent/SKILL.md) Agent Skill to create a new ScienceHands team for you from a) a source skill folder, b) a single SKILL.md, or c) from a repo URL containing a skill directory.

### DIY (Do It Yourself)

- The **Co-Advisor config** defines the orchestrator's profile (`sciencehands/agents/config/co_advisor/default.yaml`).
- A **team role config** defines the base profile for each cosolver type, shared by all cosolvers and its nested sub-agents
  (e.g., `sciencehands/agents/config/cosolver/default_team.yaml`).
- An agent **identity class** describes the configuration and scientific guidance for
  each **cosolver type** (e.g., `sciencehands/agents/config/cosolver/literature_agent.yaml`).
- The **swe-agent config** defines the profile for the software engineer agent (`sciencehands/agents/config/swe_agent/default.yaml`).

A **variation** configures the **cosolvers only**; it selects an identity class subset and optional overrides for a team. (e.g., `SH_DEFAULT_TEAM_1`) from the `sciencehands-awesome-contrib` repository.

??? note "Team manifests in sciencehands-awesome-contrib"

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

## System prompts

System prompts for the 3 role types are located at `sciencehands/agents/prompts/<role>/`.

In the YAML configs, the `system_prompt` mapping selects the jinja role prompt and supplies named include
files:

```yaml
system_prompt:
  filename: system_prompt.aa.j2
  kwargs:
    coding_filename: coding.aa.j2
    communication_filename: communication.aa.j2
    version_control_filename: version_control.aa.j2
```

??? note "Filename resolution and additional caveats"

    `filename` is resolved under the role's prompt directory. Most string values in
    `kwargs` refer to shared prompt files. `persona_filename` is an exception: it
    refers to a file in `agents/prompts/<role>/personas/`. A `*_filename` key has no effect unless the selected
    Jinja prompt actually includes it, usually with a guarded include.

    The runner also injects `security_policy_filename` when it is not configured.
    The security policy is prompt guidance, not an operating-system sandbox.
    Users can select existing prompt files and add include kwargs. Adding a new
    runtime context source requires changes to prompt assembly code, not YAML alone.


## Adding custom MCP servers

ScienceHands agents run in Docker containers using our custom agent server image,
 so you must install the MCP server's dependencies in the agent server container
 so that it's available to the agent where it runs. Also, you must supply any
credentials securely (see more about Placeholders below).

In the YAML configuration (e.g., `default_team.yaml`), the `mcpServers` mapping specifies 
how to launch each MCP server. A server entry normally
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

??? note "YAML Placeholders"

    Placeholders in the YAML configuration are replaced with their corresponding runtime values. This allows dynamic resolution of paths and other context-specific information when launching MCP servers.

    Supported placeholders currently include `{project_root}`, `{workspace_root}`,
    `{agent_name}`, `{package_root}`, `{mcp_root}`, `{identity}`, `{gh_token}`, and
    `{ablate_args}` where the selected runtime provides them. `{mcp_root}` is the
    `thes_mcp/` directory that team installs copy MCP servers into, as the
    agent-server sees it; launch a team's MCP server script as
    `{mcp_root}/third_party/<name>/mcp_server.py`, not through `{package_root}`.
    Unknown placeholders are intentionally preserved for later layers. Quote values
    that can contain spaces or shell metacharacters.

- **Top-level profiles** receive the servers declared by their selected execution
environment. 
- **Identity-class** `mcpServers` entries are merged into the effective
agent configuration.
- **Delegated sub-agents** do not inherit the role-level MCP mapping.

### Contributed MCP servers from sciencehands-awesome-contrib

Adding a standalone contributed server from `sciencehands-awesome-contrib/mcp` also requires declaring it under
`mcp_servers` in the *team manifest* (`sciencehands-awesome-contrib/agent_teams/default/team_config.yaml`), so it is materialized into `thes_mcp/` in your 
sciencehands checkout as part of the team overlay.

```yaml
mcp_servers:
  - source: hpc
    target: third_party/hpc
```

### Adding MCP servers from other sources

Servers installed independently (e.g., outside of `sciencehands-awesome-contrib/mcp`)
 do not need a team manifest `mcp_servers` entry.
Add an `mcpServers` entry to the relevant profile or identity that launches
the server.


## Adding custom Agent Skills

Users can point a role or identity at an existing packaged skill root. 

Example from the provided `data_analysis_agent` cosolver class:

```yaml
skills_dir: [skills/exploratory-data-analysis, skills/statistical-analysis, skills/statistical-power]
```

See `sciencehands/agents/config/cosolver/data_analysis_agent.yaml` after unpacking the default team.

### Single agent customization

In the role YAML configuration, `skills_dir` paths are relative to the ScienceHands package. 
The accepted form depends on where you set it:

- **Execution profile:** Use a nonempty list for custom skill roots. An empty
  list or a single string falls back to `skills/<role>`.
- **Identity class:** A string or list replaces the profile's roots; `[]`
  disables skills for that identity.
- **Nested sub-agent:** Use one path, or omit it for no skills. The child does
  not inherit its parent's skills.

### Team overlay skills

To add a new skill as part of the team overlay, place a `SKILL.md` tree in 
`sciencehands-awesome-contrib` and declare it under `skills` or `skill_packs`
 in the team's `team_config.yaml`.


## Model and condenser LLM settings

`model` selects the LiteLLM alias for the working agent and
`condenser_model` selects the alias used to summarize conversation history.
`condenser_prompt` optionally overrides the Jinja2 prompt template rendered by
`ScienceHandsSummarizingCondenser` (resolved under
`sciencehands/agents/prompts/<role>/` by default, or falling back to the
OpenHands SDK's built-in `summarizing_prompt.j2` when omitted):

```yaml
shared: &shared
  # model: litellm_proxy/gpt-5.4
  # condenser_model: litellm_proxy/gpt-5-mini
  condenser_prompt: summarizing_prompt.aa.j2
```

All three fields are optional. When commented out (default), the working model inherits
`LLM_MODEL`; the condenser inherits the effective working model.
For a delegated sub-agent that needs a specific condenser model or
prompt, set `condenser_model` or `condenser_prompt` on the child entry. Do not
rely on it inheriting the parent's condenser settings.

If `condenser_prompt` is commented out, it defaults to the OpenHands SDK's built-in summarizing prompt.

A named identity can override the top-level agent's model and condenser
settings. Use non-empty strings without surrounding whitespace. Omit a field to inherit;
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


## Co-Advisor-specific configuration

The `coadvisor` role config (`sciencehands/agents/config/coadvisor/default.yaml`) contains controls consumed directly by the daemon:

| Field | User-configurable behavior |
| --- | --- |
| `max_cosolvers` | Maximum concurrent live cosolver sessions allowed per repository |
| `max_swe_agents` | Cap for ephemeral SWE-agent delegation; `0` disables it |
| `heartbeat_static_interval_hours` | Fixed interval between heartbeats after the first beat |
| `heartbeat_body_template` | Packaged heartbeat prompt; defaults to `team_management_heartbeat.aa.j2` |
| `time_to_first_heartbeat_minutes` | Delay before the first heartbeat |

## Nested sub-agents

The built-in cosolver and contributed default-team configs explicitly register a
general-purpose sub-agent named `default`. 
It uses `default_worker.aa.j2`, terminal, file editor, and task tracker, with no
MCP servers or inherited parent skills. Sub-agent `system_prompt` values are
template filenames, not inline prompt text.

To declare a specialist sub-agent for a cosolver:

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

## Read on

For *how* ScienceHands materializes overlays, maps host vs. container paths, and
resolves identity classes at runtime, see
[Team overlay resolution](agent-assembly.md#team-overlay-resolution).