# System Prompts

ScienceHands uses Jinja templates for system prompts so behavior can be composed from reusable building blocks instead of duplicating large static prompt text.

## Why Jinja modularity matters

The prompt system is designed for three practical goals:

| Goal | Outcome |
|---|---|
| Reuse | Shared guidance can be authored once and included across roles |
| Consistency | Security, coding, and workflow policies can stay aligned across agents |
| Fast iteration | Role-specific behavior can evolve without rewriting common sections |

## Prompt assembly model

Prompt assembly in the role agent builder follows a simple sequence:

1. Resolve the role config: the built-in `default.yaml` or a named team config
	selected by `_active_team.json`.
2. Resolve `system_prompt.filename` for the selected role profile.
3. Build include kwargs from `system_prompt.kwargs`.
4. Ensure `security_policy_filename` exists; if missing, inject the shared default.
5. Resolve string-valued shared prompt kwargs under
	`sciencehands/agents/prompts/shared/`.
6. Apply any Identity Class prompt, `omit_prompt_includes`, and identity name.

The role builder always ensures `security_policy_filename` is present. It then treats each string-valued kwarg as a shared prompt include path.

Common include keys in current configs and prompts are:

| Kwarg key | Default shared template |
|---|---|
| `communication_filename` | `sciencehands/agents/prompts/shared/communication.aa.j2` |
| `coding_filename` | `sciencehands/agents/prompts/shared/coding.aa.j2` |
| `github_research_filename` | `sciencehands/agents/prompts/shared/github_research.aa.j2` |
| `security_policy_filename` | `sciencehands/agents/prompts/shared/security_policy.aa.j2` |
| `version_control_filename` | `sciencehands/agents/prompts/shared/version_control.aa.j2` |

## Current role prompt sources

### Cosolver role

Co-solver currently uses:

- `sciencehands/agents/prompts/cosolver/system_prompt.aa.j2` for coordinator behavior

Specialist identities are supplied by the selected team role config. The default
team and CFD team contribute identity-class prompt templates through the
`sciencehands-awesome-contrib` overlay; they are materialized under the active
role's prompt tree rather than hard-coded into the built-in cosolver profile.

Cosolver also supports Identity Class overlays that are injected into the base
prompt at runtime. An identity class can supply a `prompt` path,
`omit_prompt_includes`, `identity_name`, model settings, skills, and tools. The
overlay prompt is added only when the base role template includes the identity
prompt placeholder.

When an Identity Class specifies `omit_prompt_includes`, the base include kwargs are nulled so
those shared sections are skipped.

These active sub-agent prompt files live under `sciencehands/agents/prompts/cosolver`.


### Co-Advisor role

Co-advisor currently uses:

- `sciencehands/agents/prompts/coadvisor/system_prompt.aa.j2`

### SWE-agent role

SWE-agent currently uses:

- `sciencehands/agents/prompts/swe-agent/system_prompt.aa.j2`

Its prompt is intentionally non-scientific and enforces a small-task workflow:

1. Call `task_intake` first to get an issue-scoped branch.
2. Make focused changes without manual branch switching.
3. Commit and call `open_or_update_pull_request` to deliver a single PR.

### Simulated research advisor

The simulated advisor uses role-local templates such as
`auto_approve.aa.j2` and `auto_approve_with_persona.aa.j2`. Persona
files live under
`sciencehands/agents/prompts/simulated_research_advisor/personas/` and are
selected with `persona_filename` in the YAML prompt kwargs. These profiles are
benchmark and testing configurations, not the default production coadvisor.

## Shared template library

The shared prompt directory currently contains:

- `communication.aa.j2`
- `coding.aa.j2`
- `security_policy.aa.j2`
- `github_research.aa.j2`
- `security_risk_assessment.aa.j2`
- `version_control.aa.j2`


Templates not referenced by a role prompt or profile kwargs remain available for explicit inclusion but are not injected automatically.

## Prompt configuration for users

Prompt selection is configured in the role YAML under `system_prompt`:

```yaml
system_prompt:
	 filename: system_prompt.aa.j2
	kwargs:
			coding_filename: coding.aa.j2
			communication_filename: communication.aa.j2
			version_control_filename: version_control.aa.j2
```

Users can select an existing role prompt, add shared include kwargs, choose a
simulated-advisor persona, or add an identity-class prompt through a team
overlay. A `*_filename` kwarg has no effect unless the selected Jinja template
actually includes it. Adding a new context source or changing trigger data
requires Python changes in `sciencehands/agents.py` or
`sciencehands/app/base_runner.py`.

The effective prompt is composed in this order:

1. The selected role template.
2. Shared include files referenced by its kwargs.
3. The automatically supplied security-policy include.
4. An Identity Class prompt, if configured.
5. Conditional omissions requested by `omit_prompt_includes`.

The security policy is prompt-level guidance and is not an operating-system
sandbox. See [Agent Model](agent.md) for the full YAML configuration reference
and [Agent Team Harness](agent-team-harness.md) for overlay deployment modes.

## Contributor notes

When changing prompt architecture, keep these in sync in one update:

1. Role config in `sciencehands/agents/config`.
2. Template files in `sciencehands/agents/prompts`.
3. This page and [Agent Model](agent.md) so prompt behavior stays discoverable.

For team-specific prompt changes, update the relevant manifest and prompt files
under `third_party/sciencehands-awesome-contrib`, then regenerate the developer
overlay or rebuild the production image. Do not add domain-specific prompt
files back into the built-in role profile when the behavior belongs to a team.

For daemon orchestration, trigger handling, and session lifecycle details, see `App`.
