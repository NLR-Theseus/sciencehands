# ScienceHands Overlay System

ScienceHands has a reusable agent harness in this repository and contributed
team content in `third_party/sciencehands-awesome-contrib`. The overlay system
makes one selected contributed team look like ordinary ScienceHands package
content at runtime.

There is one supported team-overlay mode: **Developer overlay mode**. Docker
images are generic; they do not bake a selected team. A team-backed run must set
`SCIENCEHANDS_TEAM` on the host so the daemon can materialize the selected team
into the host checkout before runners mount it into agent-server containers.

Standalone `base_runner.py` launches do not materialize overlays; they require the
daemon to have installed the selected team first.

An overlay can add a role config, identity-class configs, identity prompts,
skills, and MCP server code. Once materialized, the rest of ScienceHands loads
those files from the normal package layout instead of needing special code for
each contributed team.

## Developer Overlay Flow

Developer overlay mode is used for both local iteration and deployed team runs.

1. Set `SCIENCEHANDS_TEAM` to a variation ID, for example
	`SH_DEFAULT_TEAM_0` or `SH_CFD_TEAM_0`.
2. Start the app from the repository checkout.
3. `sciencehands/app/app.py` calls `_maybe_auto_install_team()` once during daemon startup.
4. The installer in `third_party/sciencehands-awesome-contrib` copies the
	selected team files into the local `sciencehands/` package tree.
5. The runner bind-mounts that local `sciencehands/` tree read-only into the
	agent-server container at `/workspace/sciencehands_overlay`.
6. `ScienceHandsAgent` still reads config and skill file contents from the host
	filesystem, but embeds container-visible paths pointing at the overlay mount.

The key point is that `/workspace/sciencehands_overlay` is a container path. It
is not where the host Python process reads files from. The host process reads
from its local checkout, then writes container paths into the agent spec.

Developer overlay mode is enabled when the runner can identify the real
repository checkout. Daemon-launched sessions often run under
`~/.sciencehands_runs`, so `_developer_overlay_resources()` avoids mounting a
random session directory as if it were source code. If the checkout is not
available or incomplete, the runner falls back to the generic package resources
in the image. A requested team should be treated as a configuration error if it
cannot be materialized and mounted.

Docker builds are always generic:

```bash
bash docker/build.sh
```

The build script copies the repository into a temporary build context and builds
the agent-server image. It does not accept a team variation and does not run the
overlay materializer during image build.

## What Gets Installed

A contributed team is described by an `agent_teams/<team>/team_config.yaml`
manifest. The manifest declares:

- `role`: the ScienceHands role being extended, usually `cosolver`.
- `role_config`: the team-specific role config YAML to install under
  `sciencehands/agents/config/<role>/`.
- `identity_classes`: named capability templates such as `literature_agent`,
  each with a config YAML and prompt template.
- `variations`: variation IDs such as `SH_DEFAULT_TEAM_0`, each selecting a
  subset of identity classes and optional overrides.
- `skills`, `skill_packs`, and `mcp_servers`: additional runtime resources to
  copy into the ScienceHands tree.

The installer writes two metadata files into the target ScienceHands tree:

- `_active_team.json`: records the selected team, variation, role, role config,
  and installed identities. Runtime code uses this to select the active role
  config without requiring another CLI flag.
- `.sciencehands-awesome-contrib.json`: records ownership of generated files so
  the next install or restore can remove only files managed by the overlay.

Generated files are copied into normal ScienceHands locations, for example:

- `sciencehands/agents/config/cosolver/default_team.yaml`
- `sciencehands/agents/config/cosolver/literature_agent.yaml`
- `sciencehands/agents/prompts/cosolver/identity_classes/literature_agent.aa.j2`
- `sciencehands/skills/<skill-name>/...`
- `thes_mcp/<mcp-server-name>/...`

## Path Vocabulary

The overlay system is easiest to reason about if the path roots are kept
separate.

`project_root` is the repository workspace the agent should operate on. In
Docker runs this is usually a container path such as `/workspace/project/<repo>`.
In local runs it may be a host path. This is the target project, not the
ScienceHands package location.

`host_root` is the ScienceHands package root on the filesystem running the
current Python process. Code that loads YAML configs and skill files should use
`host_root`.

`package_root` is the ScienceHands package root as the agent-server should see
it. Paths embedded in prompts, MCP command arguments, and skill metadata use
`package_root` because those paths are later resolved by the agent-server.

`docker_volume` is the current constructor parameter used to provide a
container-visible `package_root`. Despite the name, it is not a host read path;
it is a package-root override for paths that will be consumed inside Docker.

In local construction, `host_root == package_root`. In Docker construction from
the host, they usually differ: `host_root` is the checkout or host-installed
package, while `package_root` is `/workspace/sciencehands_overlay` for a
team-backed run or `/tmp/sciencehands/sciencehands` for a generic no-team run.
When construction happens inside the agent-server container, `host_root` and
`package_root` are equal when the entrypoint selects the mounted overlay as its
package root.

`mcp_root` (the `{mcp_root}` placeholder) is the `thes_mcp/` directory that goes
with `package_root`. Team installs copy MCP servers such as HPC into
`thes_mcp/` beside `sciencehands/`, not inside it, so the overlay run also
mounts the checkout's `thes_mcp/` at `/workspace/sciencehands_mcp_overlay`.
Otherwise it is `<checkout>/thes_mcp` locally and `/tmp/sciencehands/thes_mcp`
in the image.

## Runtime Loading Flow

The daemon materializes the team before loading role configuration. The host
runner then loads that already-materialized role config before constructing an
agent.

1. `_maybe_auto_install_team()` materializes `SCIENCEHANDS_TEAM` into the local
	`sciencehands/` tree once during daemon startup when running from a checkout.
2. `_resolve_role_config_filename()` reads `sciencehands/_active_team.json`. If
	it matches the requested role, it returns the installed team role config;
	otherwise it returns `default.yaml`.
3. `base_runner.py` loads that YAML from the host checkout.
4. `_developer_overlay_resources()` decides which container-visible package root
	should be embedded into the agent spec:
	`/workspace/sciencehands_overlay` for a team-backed Developer overlay run
	(with the checkout's `thes_mcp/` mounted at `/workspace/sciencehands_mcp_overlay`),
	or `/tmp/sciencehands/sciencehands` for generic image resources.
5. `ScienceHandsAgent` reads configs and skills from `host_root`, then rewrites
	prompt, skill, and MCP paths to `package_root` where needed.

The container entrypoint has a similar but simpler job. It runs inside the
agent-server container and prefers `/workspace/sciencehands_overlay` when that
mount is present. It reads `_active_team.json` from the selected package root,
loads the cosolver role config, and registers cosolver subagents in the same
process that OpenHands will use for delegation.

## Identity Classes

Team members can be launched with an `identity_class`, for example
`literature_agent`. That identity class is a capability template. Its YAML may
declare extra prompt text, replacement tool lists, skill directories, MCP
servers, and model overrides.

`ScienceHandsAgent` resolves identity-class config in this order:

1. First, look for an installed file at
	`host_root/agents/config/<role>/<identity_class>.yaml`.
2. If that file is absent, look in contributed team manifests under
	`host_root.parent/third_party/sciencehands-awesome-contrib/agent_teams/*`.
	This fallback lets host-side agent construction read the contributed source
	when materialization failed or has not happened yet.

The first path is preferred because it reflects the materialized active overlay.
The contributed-source fallback exists because agent creation starts on the host
and should fail with a useful error rather than silently degrading when a
selected team is not fully materialized.

If more than one contributed team declares the same identity class and
`SCIENCEHANDS_TEAM` does not disambiguate it, resolution should fail rather than
silently picking the wrong capability.

## Practical Rules

Use `host_root` whenever the current Python process needs to open a config,
prompt source file, or skill file.

Use `package_root` whenever a path will be embedded into an agent spec, prompt
include, MCP command, or skill metadata that the agent-server will consume.

Use `project_root` only for the repository the agent is solving or editing.

Use `docker_volume` only to tell `ScienceHandsAgent` what container-visible
ScienceHands package root should become `package_root`.

Do not use `/workspace/sciencehands_overlay` as a host read path. It exists only
inside the agent-server container.

Do not bake local developer overlay files into an image. Images are generic;
team selection happens at runtime through `SCIENCEHANDS_TEAM` and the developer
overlay mount.

## Troubleshooting

If role config selection is wrong, inspect `sciencehands/_active_team.json` in
the host checkout and inside `/workspace/sciencehands_overlay` in the container.

If a co-solver fails with an identity-class `FileNotFoundError`, check whether
the identity config exists in one of these places:

- `sciencehands/agents/config/cosolver/<identity_class>.yaml`
- `third_party/sciencehands-awesome-contrib/agent_teams/<team>/configs/<identity_class>.yaml`

If prompt or skill paths inside the agent point at the host checkout during a
Docker run, the problem is usually a missing relocation from `host_root` to
`package_root`.

If a developer overlay is not active, confirm that the runner is launched from a
real checkout and that `third_party/sciencehands-awesome-contrib` is initialized.
The runner deliberately falls back to baked resources when it cannot identify a
valid source tree.
