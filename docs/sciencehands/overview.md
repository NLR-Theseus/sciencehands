# ScienceHands Package Overview

The ScienceHands runtime has three cooperating layers:

| Layer | Primary source | Responsibility |
| --- | --- | --- |
| Coding | `sciencehands/agents.py`, OpenHands tools, research tools | Build agents, edit and execute code, manage branches and pull requests |
| Collaboration | `sciencehands/app`, communication tools, team-management tools | Poll GitHub, route triggers, manage sessions, delegate work, and maintain team state |
| Science | `third_party/sciencehands-awesome-contrib` | Supply team role configs, identity classes, prompts, skills, and contributed MCP servers |

The app runtime and agent builder provide the stable harness. A team overlay
selects the scientific content that is materialized into that harness.
The overlay can be live-mounted for development or baked into a production
agent-server image.

See [Agent Team Harness](agent-team-harness.md) for the overlay lifecycle and
[Agent Model](agent.md) for configuration resolution and runtime permissions.

## Core runtime modules

| Module | Responsibility |
| --- | --- |
| `sciencehands.app` | GitHub polling, trigger detection, routing, and session lifecycle |
| `sciencehands.agents` | Role-based OpenHands agent construction and delegated sub-agent registration |
| `sciencehands.mcp_config` | MCP launch configuration and placeholder substitution |
| `sciencehands.handlers` | Registry mapping tool names to Python handlers |
| `sciencehands.tools.research_tools` | Issue intake, branch, repository, and pull-request workflows |
| `sciencehands.tools.communication` | Async agent-to-agent messages and outbox actions |
| `sciencehands.tools.team_management` | Team roster, discussion, assignment, and plan workflows |
| `sciencehands.agent_server_entry` | Container-side cosolver sub-agent registration before OpenHands starts |

The configuration files under `sciencehands/agents/config/<role>/` select the
profile, prompt, tools, MCP servers, and skill roots. A team overlay may add a
named role config beside the built-in `default.yaml`; it does not replace the
built-in configuration.

## Agent construction

`ScienceHandsAgent.create(...)` resolves an agent deterministically:

1. Select the role, execution environment, and active team role config.
2. Resolve the role prompt and shared Jinja includes.
3. Build OpenHands tools from `openhands_tools`.
4. Build MCP configuration with runtime placeholder substitution.
5. Load the configured skill roots.
6. Apply Identity Class overrides for models, prompts, skills, tools, and MCP.
7. Attach the conversation condenser.
8. Register configured cosolver sub-agents.

For remote Docker conversations, `agent_server_entry.py` repeats cosolver
sub-agent registration inside the agent-server process because the OpenHands
delegate registry is process-local.

## Roles and routing

| Role | Session scope | Primary operating style |
| --- | --- | --- |
| `coadvisor` | One session per repository | Orchestration, delegation, team management, and strategic guidance |
| `cosolver` | One session per repository issue | Collaborative scientific or software execution and artifact production |
| `swe-agent` | One ephemeral session per delegated task | Focused non-scientific software-engineering work |

The role name determines routing and lifecycle, not the complete set of
capabilities. YAML controls the effective prompts, OpenHands tools, MCP servers,
skills, models, and delegated specialists.

In the standard async cowork model:

- The coadvisor receives repository-scoped GitHub activity and coordinates the
    team.
- Each delegated issue receives a stable issue-scoped cosolver session.
- A cosolver can receive follow-up work through its inbox without restarting
    the conversation.
- A delegated SWE-agent is one-shot and opens its own focused pull request.

The deprecated `solve` configuration is not part of the current default role
model and should not be used for new deployments.

## Team and science layer

The contrib submodule contains the current team catalog. For example:

- `SH_DEFAULT_TEAM_0` provides the general-purpose default team with data
    analysis, literature, HPC, plan-verification, and review identities.


Each variation is declared by a schema-version-2 `team_config.yaml` manifest.
The manifest selects role configs, identity classes, prompts, skill packs,
individual skills, and MCP server source trees. Installation records the active
team in `_active_team.json` and records generated paths in the target package's
`.sciencehands-awesome-contrib.json` ownership file.

For developer checkouts, set `SCIENCEHANDS_TEAM` and let the runner materialize
and mount the generated science layer. Docker images are generic and do not bake
a selected team variation.

## Application runtime

The app daemon watches one repository and acts as an event router:

1. Poll GitHub for mentions, labels, issue/PR activity, and team-management
    events.
2. Route events to the appropriate repository or issue session.
3. Write incoming work to session inbox files.
4. Let `base_runner.py` inject messages into long-lived OpenHands conversations.
5. Bridge container outbox actions back to the daemon.
6. Persist status, conversation usage, and session registry state for recovery
    and observability.

Team-management heartbeats are daemon-originated triggers. They allow the
coadvisor to reconcile the roster, discussion, assignments, and plan without
requiring a pull request for every coordination event.

See [App](app.md) for trigger routing, authentication, session recovery,
heartbeat behavior, and CLI options.

## Prompt, tool, and skill configuration

- [System Prompts](system-prompts.md) describes Jinja prompt composition,
    shared includes, and Identity Class prompt overlays.
- [Tools](tools.md) describes handler and MCP-facing tool behavior.
- [Agent Model](agent.md) contains the section-by-section YAML configuration
    reference, including user-configurable fields and model precedence.
- [Agent Team Harness](agent-team-harness.md) describes overlay manifests,
    Developer overlay mode, and the default and CFD teams.

This division keeps the overview architectural. Detailed behavior belongs to
the page that owns the corresponding runtime boundary.
