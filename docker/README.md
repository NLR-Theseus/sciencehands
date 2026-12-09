# OpenHands Custom Runtime Docker Configuration

This directory contains Docker configuration files for building and deploying a custom OpenHands agent-server environment for sciencehands.

## Contents

- `Dockerfile` - Defines the custom OpenHands agent-server image with ScienceHands and additional tools.
- `build.sh` - Script to build the generic Docker image.


## Features

The image currently includes:

  - `gh-sub-issue` - Extension for managing GitHub sub-issues

## Usage


### Development

Published images live on GitHub Container Registry under the `NLR-Theseus`
org (`ghcr.io/nlr-theseus/agent-server-source-theseus`). Anyone with write
access to this repository can publish; see [Image naming and
publishing](#image-naming-and-publishing). For personal experiments, build under
your own name with `AGENT_SERVER_REPO` and don't push.

This directory builds the Docker image used by ScienceHands sessions. The
image extends the OpenHands agent-server base image with the ScienceHands
package, Open Deep Research, runtime dependencies,
and the `gh-sub-issue` GitHub CLI extension.

Python packages are installed from `requirements.txt` in this directory, the
fully resolved set for ScienceHands, Open Deep Research and the HPC MCP server.
After changing `pyproject.toml`, `requirements.in` or the ODR submodule commit,
regenerate it with `./docker/lock-requirements.sh` from the repo root and commit
the result. The build runs `pip check` and an import smoke test, so an
incompatible combination fails the build rather than a session.

Team overlays are not baked into Docker images. Select a variation with
`SCIENCEHANDS_TEAM` at runtime; the runner materializes the overlay from the
`third_party/sciencehands-awesome-contrib` submodule and mounts the generated
ScienceHands resources read-only into the agent container.

See [Agent Teams and Configuration](../docs/agent-team-harness.md) for team
selection and YAML configuration, and [Agent Assembly](../docs/agent-assembly.md) for
overlay internals and runtime behavior.

## Files

- `Dockerfile` defines the image and installs the prepared ScienceHands tree at
  `/tmp/sciencehands`.
- `build.sh` prepares a temporary build context and runs `docker build`.

## Requirements

Install or make available on the host:

- Docker with permission to build images
- Git and Git submodules
- `rsync`

Initialize the required submodules from the repository root:

```bash
git submodule update --init --recursive
```

The build script initializes the Open Deep Research submodule automatically.

## Build an image

From the repository root, build the current checkout:

```bash
bash docker/build.sh
```

The script copies the repository into a temporary build context. The root
`.dockerignore` is an allowlist: only the package metadata, `sciencehands/`,
`thes_mcp/`, `third_party/sciencehands-awesome-contrib/` and `docker/` reach the
image, without caches, logs, `.claude/` or credential files. Add a path there on
purpose if the image needs it. The resulting image is generic; it does not
include a selected team variation.

## Developer overlay workflow

Select teams at runtime:

```bash
export SCIENCEHANDS_TEAM=SH_CFD_TEAM_0
bash scripts/run_app.sh --repo OWNER/REPO
```

When the runner starts, it uses the repository checkout root rather than the
daemon session directory to run the materializer. It then mounts the generated
package resources at `/workspace/sciencehands_overlay`. Changes to the contrib
submodule require rerunning the installer or restarting the relevant session.

The mount is read-only inside the agent container. The image remains generic.

## Image naming and publishing

The default image is `ghcr.io/nlr-theseus/agent-server-source-theseus:<VERSION>`.
Override the registry, repository or tag with environment variables:

```bash
AGENT_SERVER_REGISTRY=ghcr.io/my-org \
AGENT_SERVER_TAG=dev \
bash docker/build.sh

# or a full repository name (takes precedence over AGENT_SERVER_REGISTRY)
AGENT_SERVER_REPO=my-user/sciencehands-agent-server bash docker/build.sh
```

The base image is set by the `BASE_IMAGE` build argument in the `Dockerfile`
and is also mirrored to `ghcr.io/nlr-theseus`.

Version bumps update `VERSION` and select the resulting tag:

```bash
bash docker/build.sh --patch
bash docker/build.sh --minor
bash docker/build.sh --major
```

A local build targets this machine's platform. To build for another one, for
example to try the x86 image on an ARM Mac (it runs under emulation, so it is
slow):

```bash
bash docker/build.sh --platform linux/amd64
```

Build and publish an image, including the `latest` tag:

```bash
bash docker/build.sh --push
```

A push publishes one multi-platform image, for `linux/amd64` and
`linux/arm64` by default, so x86 and ARM hosts pull the same tag. Set
`AGENT_SERVER_PLATFORMS` (comma-separated) to change the list. The builder
must support multi-platform builds: Docker Desktop with the containerd image
store does. On a single Linux host, install emulation for the other
architecture, then create a builder:

```bash
docker run --privileged --rm tonistiigi/binfmt --install all
docker buildx create --use
```

A buildx builder with a native node for each platform needs no emulation.

The script pushes both the versioned image and `<repository>:latest`. Before
pushing, it builds each platform locally and checks it for credential files
(`*.env`, `*.pem`, `*.key`, SSH keys) and local files (`.claude/`, `*.log`),
then scans `/tmp/sciencehands` with
[gitleaks](https://github.com/gitleaks/gitleaks), which must be installed. It
refuses to push if either check finds anything for any platform.

**Access.** The `Dockerfile` labels the image with this repository, so the
package on ghcr.io is linked to it. With "Inherit access from source
repository" enabled in the package settings, anyone with write access to the
repo can push. To push, log in once with a classic personal access token that
has the `write:packages` scope:

```bash
echo "$TOKEN" | docker login ghcr.io -u <github-user> --password-stdin
```

If the package is internal rather than public, machines that pull the image
also need `docker login ghcr.io`, with a token that has `read:packages`.

## Runtime image behavior

The image starts:

```text
/agent-server/.venv/bin/python -m sciencehands.agent_server_entry
```

The entrypoint registers cosolver sub-agents in the agent-server process, then
hands control to OpenHands. This in-process registration is required because
the OpenHands delegated-agent registry is local to the server process.

The Dockerfile also configures:

- `MCP_TOOL_TIMEOUT_SECONDS`, defaulting to 3600 seconds for long-running tools
- Extended delegated-agent iteration and child-agent limits
- The `gh-sub-issue` extension
- ScienceHands, Open Deep Research, and runtime dependencies in the agent-server
  virtual environment

## Troubleshooting

If a container uses the wrong team, inspect `sciencehands/_active_team.json` in
the host checkout and confirm the generated package is mounted at
`/workspace/sciencehands_overlay`. The runtime falls back to `default.yaml` when
the active-team file is missing, invalid, or for a different role.

