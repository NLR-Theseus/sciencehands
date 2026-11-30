# Agent Team Harness

## Purpose

ScienceHands separates the agent harness from the scientific content that the
harness loads. The harness is the reusable coding and collaboration runtime:
it starts agent sessions, builds prompts, manages OpenHands conversations,
routes messages, and provides the shared GitHub workflow. Team overlays supply
the science layer: role configurations, identity prompts, skills, and MCP
servers for a particular scientific workflow.

This separation lets the same ScienceHands runtime execute different teams
without turning every team experiment into a fork of the main repository. The
authoritative overlay repository is the `sciencehands-awesome-contrib`
submodule.

## Agent profiles and identities

The built-in `cosolver` profile provides the standard agent setup: the base
prompt, OpenHands tools, shared MCP tools, communication tools, and the
delegation mechanism. A team role config extends that profile with registered
sub-agents and team-level settings.

An identity class is a recruitable scientific capability. Its YAML file can
override or extend the base profile with a specialist prompt, skill directory,
model, condenser model, OpenHands tools, or MCP servers. The effective agent is
the result of merging the harness profile, the selected team role config, and
the identity-class overlay.

The important distinction is:

- A **team role config** describes the team workflow and the identities it can
  recruit.
- An **identity class** describes the configuration and scientific guidance for
  one kind of specialist.
- A **variation** selects an identity subset and optional overrides for an
  experiment or deployment.

## sciencehands-awesome-contrib

`sciencehands-awesome-contrib` is a git submodule containing the materializer
and its source content:

## Team manifests

A team manifest is the composition boundary between the overlay repository and
the ScienceHands package. It declares:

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
CFD role config is installed as `agents/config/cosolver/cfd.yaml`, while
`_active_team.json` records that `cfd.yaml` is the active config for the
`cosolver` role.

The installer also writes the generated ownership file
`.sciencehands-awesome-contrib.json` into the target ScienceHands package. It
is not source-controlled in the contrib repository. It records the generated
paths so a variation switch or `--restore` can remove only overlay-owned files.
Built-in files and unowned files are protected.

Read more about the [team overlay system](overlay-system.md).

## Team catalog

### Default team

The default team is declared in
`agent_teams/default/team_config.yaml` and uses variation
`SH_DEFAULT_TEAM_0`. It provides the general-purpose scientific team:

- `data_analysis_agent` for exploratory scientific data analysis
- `literature_agent` for literature-oriented work
- `hpc_agent` for HPC execution support
- `plan_verifier_agent` for plan validation
- `reviewer_agent` for independent review

The default manifest installs the exploratory-data-analysis and plan-verifier
skills, plus the standalone HPC MCP server. It is the baseline team for
validating the overlay mechanism.

## Runtime resolution

The selected configuration is resolved in two places:

1. The host runner uses `_active_team.json` to choose the role-config filename
   when no explicit role-config override was supplied.
2. The container entrypoint uses the same file before registering cosolver
   sub-agents in the agent-server process.

If the active manifest is absent, malformed, or does not match the running
role, resolution falls back to `default.yaml`. This keeps a generic no-team run
bootable and prevents a stale team selection from being interpreted as a valid
role config.

MCP servers are materialized as direct script paths. For example, the HPC
server is copied from `mcp/hpc` in the contrib repository to
`sciencehands/thes_mcp/third_party/hpc`. Commands use the `{package_root}` placeholder,
which is resolved when the MCP configuration is built. The copied server does
not need to become an importable Python package in the ScienceHands source
tree.

## Operational guardrails

- Keep team content in the contrib repository; keep harness lifecycle logic in
  `sciencehands`.
- Add a manifest variation rather than editing a role config for each
  experiment.
- Do not overwrite or rename the built-in `default.yaml`.
- Use `--restore` to remove a generated overlay; it relies on the ownership
  manifest and leaves unowned files untouched.
- Restart the relevant session after changing overlay content so the runner
  rematerializes and remounts the selected team.
- Test both the materializer and the Developer overlay runtime resolver when
  changing a manifest.

The relevant regression coverage is in
`tests/test_unpack_sciencehands.py`,
`tests/app/test_team_overlay_resolution.py`, and
`tests/app/test_developer_overlay.py`.
