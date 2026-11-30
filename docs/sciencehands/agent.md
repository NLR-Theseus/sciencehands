# ScienceHands Agent Model

This page describes how ScienceHands assembles, runs, and limits individual agent team members. It is
the runtime companion to [Agent Team Harness](agent-team-harness.md), which
documents the team overlay format and Developer overlay deployment mode.

ScienceHands has two related configuration concerns:

- The **harness** in `sciencehands` owns session lifecycle, prompt assembly,
  collaboration, GitHub actions, and OpenHands integration.
- The **science layer** in `third_party/sciencehands-awesome-contrib` owns
  team role configs, identity classes, prompts, skills, and contributed MCP
  servers.

An agent is the resolved result of both concerns. A team overlay adds domain
capability; it does not replace the coding and collaboration harness.

## Source-of-truth hierarchy

When behavior differs from expectation, inspect the effective configuration in
this order:

1. The role profile and selected team role config under
  `sciencehands/agents/config/<role>/`.
2. Prompt templates under `sciencehands/agents/prompts/`, including shared
  includes and identity overlays.
3. OpenHands tools, MCP servers, and skills declared by the resolved YAML.
4. Python assembly and runtime in `sciencehands/agents.py`,
  `sciencehands/mcp_config.py`, and `sciencehands/app/base_runner.py`.
5. Deployment environment such as `SCIENCEHANDS_TEAM`, model settings, and
  GitHub credentials.

For a cosolver, `_active_team.json` selects the installed named role config
when no explicit role-config override is supplied. A missing or invalid active
manifest falls back to the built-in `default.yaml`.

## Roles, profiles, and identities

The runtime packages three top-level roles:

| Role | Session scope | Primary purpose |
| --- | --- | --- |
| `coadvisor` | One session per repository | Orchestration, delegation, team management, and human-facing coordination |
| `cosolver` | One session per repository issue | Collaborative scientific or software execution, including delegated specialists |
| `swe-agent` | One ephemeral session per delegated task | Focused software-engineering work; the session exits after its task |

The role name controls routing and lifecycle, not the complete capability set.
Capabilities come from the effective profile: `openhands_tools`, `mcpServers`,
prompt kwargs, skills, and delegation settings.

The generic cosolver profile supplies the standard coding and collaboration setup.
An installed team role config, such as `cfd.yaml`, can add team-level
sub-agents and settings while leaving the built-in `default.yaml` untouched.
An identity class is a recruitable specialist configuration. It may override
the model, condenser model, prompt, skills, OpenHands tools, or MCP servers for
that specialist.

The distinction is intentional:

- A **role config** describes how a team operates and which specialists it can
  recruit.
- An **identity class** describes one specialist capability.
- A **variation** selects identity classes and optional overrides for a named
  deployment or experiment.

The available contributed variations are documented in
[Agent Team Harness](agent-team-harness.md#team-catalog).

## Agent construction

`ScienceHandsAgent.create(...)` performs the following assembly:

1. Validate the role, execution environment, and effective YAML profile.
2. Resolve the base prompt and shared prompt includes.
3. Add the shared security policy when the profile does not specify one.
4. Build the OpenHands tool list from `openhands_tools`.
5. Build MCP configuration and substitute runtime placeholders such as
   `{project_root}`, `{package_root}`, `{mcp_root}`, and `{ablate_args}`.
6. Load the configured skill directory or directories.
7. Resolve the working-agent and condenser models.
8. Attach the OpenHands LLM summarizing condenser.
9. For `cosolver`, register the configured delegated sub-agents.

The container entrypoint repeats the cosolver sub-agent registration inside the
agent-server process. This is required because OpenHands delegate registries
are process-local; host-side registration alone does not populate the registry
used by a remote conversation inside the container.

## YAML configuration reference

ScienceHands agent YAML files live under
`sciencehands/agents/config/<role>/`. The current files are:

| File | Purpose |
| --- | --- |
| `coadvisor/default.yaml` | Repository-level orchestration, delegation, and team-management heartbeat |
| `cosolver/default.yaml` | Issue-level scientific execution and delegated specialist configuration |
| `swe-agent/default.yaml` | Ephemeral software-engineering worker |
| `simulated_research_advisor/*.yaml` | Benchmark and simulation profiles with selectable personas |

Team overlays add named role configs beside these built-in files. For example,
the CFD overlay installs `cosolver/cfd.yaml`; it does not overwrite
`cosolver/default.yaml`. The selected execution environment is normally
`default` for Docker and `default_no_docker` for local execution.

### Role identity

The top-level `role` identifies the runtime role loaded by the daemon. It must
match the directory and the role requested by the runner. Users normally do
not change this field when tuning a profile; to create a different runtime
role, add the corresponding Python routing and lifecycle behavior as well.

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
Identity class YAML and delegated sub-agent entries may override any of these
fields. A sub-agent entry takes precedence over its identity class, which takes
precedence over the execution profile, which finally inherits the runner
environment.

Use non-empty strings without surrounding whitespace. Omit a field to inherit;
do not set it to YAML `null`.

### Completion-token caps

`max_output_tokens` caps the **working agent's** completion length and is
inherited by the condenser. `condenser_max_output_tokens` applies to the
**condenser only** and overrides that inheritance:

```yaml
shared: &shared
  max_output_tokens: 32000
  condenser_max_output_tokens: 8000
```

Both are optional positive integers, follow the same precedence as `model`, and
may be set on identity classes and sub-agent entries. Omit either to let the SDK
derive it from LiteLLM model info — note that derivation produces no cap for a
proxy alias LiteLLM has no model info for, so set the value explicitly when
running against a custom gateway model.

### Stuck detection

`stuck_detection` is a top-level role key (not a profile key) controlling the
SDK's stuck detector, which aborts a conversation stuck in repeated
action/observation cycles or an agent monologue of repeated messages:

```yaml
role: coadvisor
stuck_detection: false
```

Defaults to `true`. Must be a YAML boolean — a quoted `"false"` is rejected
rather than silently read as enabled.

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

`filename` is resolved under the role's prompt directory. String values in
`kwargs` are resolved against shared prompt resources when the prompt builder
constructs the agent. A `*_filename` key has no effect unless the selected
Jinja prompt actually includes it, usually with a guarded include.

The runner also injects `security_policy_filename` when it is not configured.
The security policy is prompt guidance, not an operating-system sandbox.
Users can select existing prompt files and add include kwargs. Adding a new
runtime context source requires changes to prompt assembly code, not YAML alone.

### `skills_dir`

`skills_dir` selects the skill root relative to the ScienceHands package. It may
be a string or a list of paths. If an identity class supplies this field, it
replaces the execution profile's value rather than appending to it. An empty
list intentionally gives that identity no skills. If no path is configured,
the loader falls back to `skills/<role>`.

Users can point a role or identity at an existing packaged skill root. To add a
new skill, place a `SKILL.md` tree in the appropriate source repository and
make sure the selected Developer overlay includes it.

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

`mcpServers` maps a logical server name to its launch configuration. A server
entry normally contains `command`, `args`, and `timeout`; it may also contain a
`tools` mapping that renames or exposes selected handlers:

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
Unknown placeholders
are intentionally preserved for later layers. Quote values that can contain
spaces or shell metacharacters.

Top-level profiles receive the servers declared by their selected execution
environment. Delegated sub-agents do not inherit the role-level MCP mapping;
each sub-agent entry must declare its own `mcpServers`, including `{}` when it
needs none. Identity-class `mcpServers` entries are merged into the effective
agent configuration.

Users can select existing servers, change timeouts, and adjust tool mappings.
Adding a new handler requires a tool module, handler registration, and the YAML
mapping. Adding a standalone contributed server also requires the team manifest
to materialize its source into `thes_mcp/`.

### Role-level runtime controls

Some role files contain controls consumed directly by the daemon:

| Field | Roles | User-configurable behavior |
| --- | --- | --- |
| `max_cosolvers` | `coadvisor`, simulated advisor | Maximum concurrent or retained cosolver sessions allowed by that deployment |
| `max_swe_agents` | `coadvisor` | Cap for ephemeral SWE-agent delegation; `0` disables it |
| `enable_team_management` | `coadvisor`, simulated advisor | Enables roster, discussion, assignment, and heartbeat management |
| `heartbeat_mode` | `coadvisor`, simulated advisor | `static` uses a fixed interval; `dynamic` lets the coadvisor schedule the next beat |
| `heartbeat_static_interval_hours` | static heartbeat profiles | Fixed interval after the first heartbeat |
| `heartbeat_body_template` | `coadvisor` | Packaged heartbeat prompt; defaults to `team_management_heartbeat.aa.j2` |
| `autonomous_mode` | `coadvisor` | When `true`, appends the team bootstrap prompt to an initial `discussion_comment` trigger. Default `false` |
| `team_trigger_template` | `coadvisor` | Packaged prompt filename used when `autonomous_mode` is enabled; defaults to `team_trigger.aa.txt` |
| `time_to_first_heartbeat_minutes` | heartbeat profiles | Delay before the first heartbeat |
| `heartbeat_interval_min_hours` | dynamic heartbeat profiles | Lower scheduling bound |
| `heartbeat_interval_max_hours` | dynamic heartbeat profiles | Upper scheduling bound |
| `heartbeat_interval_step_hours` | dynamic heartbeat profiles | Scheduling grid step |

The checked-in simulated-advisor profiles intentionally use short test
intervals; do not copy those cadence values into production without deciding
that the higher trigger frequency is acceptable.

### `<role>_subagents`

The built-in cosolver and contributed default-team configs explicitly register a
general-purpose worker named `default`, used when `spawn` omits `agent_types`.
It uses `default_worker.aa.j2`, terminal, file editor, and task tracker, with no
MCP servers or inherited parent skills. Sub-agent `system_prompt` values are
template filenames, not inline prompt text.

Delegated specialists are declared under a role-derived list key, such as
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

Each entry needs a unique `name`, a useful `description`, and an `mcpServers`
mapping. Sub-agents do not inherit role-level MCP servers. `model`,
`condenser_model`, `system_prompt`, and `skills_dir` are optional and inherit or
remain empty according to the registered sub-agent behavior.

For contributed teams, prefer declaring team specialists in the team role
config under `sciencehands-awesome-contrib/agent_teams/<team>/configs/` rather
than adding domain-specific entries to the built-in cosolver profile.

### Configuration changes users can make

YAML is the right place to:

- Select an existing model or condenser alias.
- Choose prompt files and shared prompt includes.
- Select or replace packaged skill roots.
- Enable, remove, or configure supported OpenHands tools.
- Select MCP servers, timeouts, command arguments, and exposed tool names.
- Tune coadvisor capacity and heartbeat cadence.
- Define cosolver sub-agents and their per-agent overrides.
- Select a team variation through the overlay workflow.

YAML is not sufficient by itself to:

- Add a new role or session-routing policy.
- Implement a new OpenHands tool or MCP handler.
- Change trigger parsing, inbox/outbox lifecycle, or branch protection logic.
- Make a host path available inside a container.
- Materialize a new contributed MCP server without updating its team manifest.

After changing YAML, validate the selected profile, prompt paths, skill paths,
MCP commands, and sub-agent registration. For an overlay change, test both the
materializer and the runtime resolver; for a production deployment, rebuild the
image after the source checkout has been materialized.

## Team overlay resolution

The overlay lifecycle is described in detail in
[Agent Team Harness](agent-team-harness.md). At runtime:

1. `SCIENCEHANDS_TEAM` names a variation, for example
   `SH_DEFAULT_TEAM_0` or `SH_CFD_TEAM_0`.
2. `unpack_sciencehands.py` resolves the variation across the contrib team's
   `team_config.yaml` manifests.
3. The selected role config, identity files, prompts, skills, and MCP servers
   are copied into the ScienceHands package.
4. `_active_team.json` records the team, variation, role, role-config filename,
   and installed identities.
5. `.sciencehands-awesome-contrib.json` records generated paths in the target
   package. It is generated metadata, not a file tracked by the contrib repo.
6. The host runner and container entrypoint read `_active_team.json` to resolve
   the cosolver role config.

## Runtime session model

At runtime, `app.py` and `base_runner.py` create Docker-backed OpenHands
sessions:

- The target repository is cloned into
  `/workspace/project/<repo_name>` using the selected GitHub identity.
- The initial trigger is converted into a prompt containing trigger metadata
  and, where applicable, the current issue or PR thread.
- A long-lived conversation is reused for each persistent session.
- New inbox triggers are processed sequentially and injected with
  `conversation.send_message()`.
- A live cosolver can receive a follow-up without restarting its conversation.
- The coadvisor waits for its active turn to finish before injecting another
  message.
- An SWE-agent waits for its one delegated task and then shuts down.
- Container outbox files are bridged to the host and executed as app actions.
- Usage snapshots are written to `usage.json` and aggregated by the daemon.

Session scope is:

| Role | Default session key |
| --- | --- |
| `coadvisor` | Repository |
| `cosolver` | Repository and issue |
| `swe-agent` | Delegated task, ephemeral |

Relevant runtime modules are:

- [sciencehands/app/app.py](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/app.py)
- [sciencehands/app/session_manager.py](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/session_manager.py)
- [sciencehands/app/base_runner.py](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/base_runner.py)
- [sciencehands/app/actions.py](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/actions.py)

## Context window assembly

Each turn is assembled from:

1. The effective system prompt, role includes, and shared security policy.
2. Trigger metadata: kind, repository, issue or discussion number, actor, URL,
   and body.
3. GitHub issue or PR thread context when the trigger has an applicable number.
4. The session conversation history, bounded by the OpenHands condenser.
5. Files and runtime state accessed through terminal, file editor, and MCP
   tools.

The runner-side trigger builder is
`build_GitHub_trigger_prompt` in `base_runner.py`. Its current call path passes
the trigger and fetched issue context; optional `repo_instructions` and
`agents_md` parameters exist but are not implicitly loaded by that call.

The condenser limits context growth. Its size and model behavior are configured
in `sciencehands/agents.py`, with environment overrides documented in the app
configuration reference.

## Capability and identity permissions

ScienceHands separates what an agent is configured to attempt from what its
GitHub identity is permitted to do.

### Configured capabilities

Role and identity YAML determine what an agent can attempt:

- `openhands_tools` controls built-in tools such as `terminal`, `file_editor`,
  and `delegate`.
- `mcpServers` controls research, communication, GitHub, ODR, and HPC tools.
- `skills_dir` selects the scientific skill content available to the agent.
- `ablate` can remove selected MCP tools from a profile.

### GitHub and host permissions

GitHub and host permissions determine what those attempts can actually do:

- `GH_TOKEN` and `GITHUB_TOKEN` carry the GitHub App's installation token, which the daemon mints and hands to runners and containers.
- The Team Renderer GitHub App, required for team management, can bypass
  protected-branch rules for generated team files.
- `SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN` is an optional host-side admin
  token used only for configuring that ruleset bypass; it is not placed in
  `secrets.env` or injected into agent containers.

A tool being present does not imply that the token has sufficient GitHub or
filesystem permission for the operation.

## GitHub workflow boundaries

The normal software-development flow is:

1. Work on `sciencehands/issue-<N>-<slug>`.
2. Push the branch.
3. Open or update a pull request to the default branch.
4. Human reviewers merge according to repository policy.

`task_intake` establishes the issue-scoped branch, and
`open_or_update_pull_request` checks that the current branch matches the
expected research branch and is not the default branch.

This is a workflow guard, not a complete sandbox. The container terminal can
run arbitrary `git` and `gh` commands available to its token, and mounted
credentials must be treated as privileged automation state.

## Access boundaries

Agents normally can access:

- The cloned target repository under `/workspace/project`.
- Mounted prompts, skills, and MCP server paths.
- GitHub resources allowed by the supplied token.
- Their session inbox, outbox, status, conversation, and usage files.

Agents cannot assume access to:

- Other repositories or organization resources not granted by the token.
- Host filesystem paths that are not explicitly mounted.
- Protected-branch direct pushes without a bypass identity.

The relevant mounts and credential setup are implemented in
`sciencehands/app/base_runner.py`.

## Operational guardrails

- Keep lifecycle and collaboration logic in `sciencehands`; keep scientific
  content in `sciencehands-awesome-contrib`.
- Add or select a manifest variation instead of editing the built-in role
  profile for each experiment.
- Keep `default.yaml` intact; named team role configs coexist beside it.
- Treat the security policy prompt as guidance, not an OS-level sandbox.
- Keep the agent-shared GitHub token non-admin when possible.
- Use the dedicated provisioning token only for narrow ruleset setup.
- Team-management bootstrap and the ruleset bypass are best-effort and should
  not prevent daemon startup. A missing renderer App id does: team management
  needs the App.
- Test both materialization and runtime resolution when changing a team
  manifest.

Relevant tests include:

- `workflow` capability to push files under `.github/workflows/`
- Repo admin for setting the renderer App's secrets and editing ruleset bypass

Recommended deployment pattern:

- Keep the GitHub App non-admin; admin-only operations use `SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN`.
- Use dedicated admin/provision identity only for one-time or narrow branch-protection bypass setup.

Code references:

- [sciencehands/settings.py](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/settings.py) (the GitHub App settings, optional `SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN`; set with `sciencehands init`)
- [sciencehands/app/team_protection.py](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/team_protection.py) (ruleset bypass write logic and admin requirement)
- [sciencehands/app/team_setup.py](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/team_setup.py) (host-side scaffold init)
- [sciencehands/team/scaffold/install.sh](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/team/scaffold/install.sh) (workflow installation and setup PR)

## Main branch protection handling

ScienceHands is designed so normal agent development goes through PRs:

1. Work on `sciencehands/issue-<N>-<slug>` branch.
2. Push branch.
3. Open/update PR to default branch.
4. Human review/merge according to repo rules.

Special case: team-roster rendering.

- Generated team files may need direct protected-branch updates.
- This uses a dedicated renderer GitHub App identity on ruleset bypass.
- The App is required when team management is on; `sciencehands github-app create --renderer` creates it.
- Daemon auto-appends that App to the PR-requiring ruleset bypass list when its token is authorized.
- Agent account remains gated by branch protection in this model.

Code references:

- [sciencehands/app/app.py](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/app.py) (calls `initialize_team_on_repo` and `ensure_team_render_bypass` when enabled)
- [sciencehands/app/team_protection.py](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/team_protection.py) (`ensure_team_render_bypass` append-only bypass behavior)
- [sciencehands/team/scaffold/install.sh](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/team/scaffold/install.sh) (workflow installation and setup PR flow)

## What agents can and cannot access

### Can access (runtime-default)

- Cloned target repo in container workspace
- Mounted ScienceHands prompts/skills/MCP code paths
- GitHub API/resources permitted by provided token(s)
- Session inbox/outbox artifacts and status files

Code references:

- [sciencehands/app/base_runner.py](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/base_runner.py) (repo clone path, mounted volumes, outbox/inbox/status files)
- [sciencehands/app/session_manager.py](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/session_manager.py) (workspace/session directories)

### Cannot assume access to

- Other repos/org resources not granted by token permissions
- Host-machine filesystem paths not mounted into workspace
- Protected-branch direct pushes when using a non-bypass identity

Code references:

- [sciencehands/app/base_runner.py](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/base_runner.py) (explicit container volume mounts)
- [sciencehands/tools/research_tools.py](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/tools/research_tools.py) (`open_or_update_pull_request_handler` branch checks)
- [sciencehands/team/scaffold/install.sh](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/team/scaffold/install.sh) (protected-branch notes)
- [sciencehands/app/team_protection.py](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/team_protection.py) (bypass requires configured app + write access)

## Operational guardrails and known caveats

- Security policy prompt (`security_policy.aa.j2`) is advisory prompt-level policy, not OS-level sandboxing.
- Team-management bootstrap is best-effort and intentionally non-fatal to daemon startup, but the daemon will not start team management without the renderer App id.
- Ruleset bypass automation is additive/idempotent (append-only to existing PR-requiring rulesets).
- Sub-agent registration is currently automatic for `cosolver` role based on `cosolver_subagents` config.

Code references:

- [sciencehands/agents/prompts/shared/security_policy.aa.j2](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/agents/prompts/shared/security_policy.aa.j2)
- [sciencehands/app/team_setup.py](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/team_setup.py) (best-effort init behavior)
- [sciencehands/app/team_protection.py](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/app/team_protection.py) (append-only, non-destructive ruleset updates)
- [sciencehands/agents.py](https://github.com/NLR-Theseus/sciencehands/blob/main/sciencehands/agents.py) (`_register_subagents_from_config` + `register_subagents`)
- `tests/test_unpack_sciencehands.py`
- `tests/app/test_team_overlay_resolution.py`
- `tests/app/test_developer_overlay.py`
