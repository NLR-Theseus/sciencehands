#!/bin/bash
set -e

#### Usage (from the repository root)
## Dev: just rebuild with whatever the current version is to test development changes
# bash docker/build.sh

## Dev: use a personal image name (no push needed)
# AGENT_SERVER_REPO=OWNER/agent-server-dev bash docker/build.sh

## Dev: build for another platform, e.g. to test the x86 image on an ARM Mac
## (runs under emulation, so it is slow)
# bash docker/build.sh --platform linux/amd64

## Publishing goes to GitHub Container Registry under the NLR-Theseus org.
## Log in once with a classic token that has the write:packages scope:
# echo "$TOKEN" | docker login ghcr.io -u <github-user> --password-stdin

## A push publishes one image for every platform in AGENT_SERVER_PLATFORMS
## (default linux/amd64 and linux/arm64), so x86 and ARM hosts pull the same
## tag. Each platform is built and checked locally first. This needs a builder
## that can build multi-platform images: Docker Desktop with the containerd
## image store does; on a single Linux host, install emulation
## (docker run --privileged --rm tonistiigi/binfmt --install all), then
## `docker buildx create --use`. See docker/README.md.

## Release: bump patch and push (1.0.0 → 1.0.1)
# bash docker/build.sh --patch --push

## Release: bump minor and push (1.0.0 → 1.1.0)
# bash docker/build.sh --minor --push

## Release: specific tag override
# AGENT_SERVER_TAG=hotfix-123 bash docker/build.sh --push

# Paths below are relative to the repository root; run from anywhere.
cd "$(dirname "$0")/.."

# Registry + namespace. Names on ghcr.io must be lowercase.
REGISTRY_NS="${AGENT_SERVER_REGISTRY:-ghcr.io/nlr-theseus}"
REPO="${REGISTRY_NS}/agent-server-source-theseus"
VERSION_FILE="./VERSION"

# Read version from file (create if missing)
if [ ! -f "$VERSION_FILE" ]; then
  echo "1.0.0" > "$VERSION_FILE"
fi
VERSION=$(cat "$VERSION_FILE")

# Allow overrides via env vars
REPO="${AGENT_SERVER_REPO:-$REPO}"
TAG="${AGENT_SERVER_TAG:-$VERSION}"
IMAGE="${REPO}:${TAG}"

# Platforms a pushed image is published for.
PLATFORMS="${AGENT_SERVER_PLATFORMS:-linux/amd64,linux/arm64}"

# Parse flags
PUSH=false
BUMP=false  # patch | minor | major
PLATFORM=""  # local (non-push) build only; empty means this host's platform
while [[ "$#" -gt 0 ]]; do
  case $1 in
    --push)   PUSH=true ;;
    --patch)  BUMP=patch ;;
    --minor)  BUMP=minor ;;
    --major)  BUMP=major ;;
    --platform)
      [ -n "$2" ] || { echo "--platform needs a value, e.g. linux/amd64"; exit 1; }
      PLATFORM="$2"; shift ;;
    *) echo "Unknown flag: $1"; exit 1 ;;
  esac
  shift
done
if [ "$PUSH" = true ] && [ -n "$PLATFORM" ]; then
  echo "--platform is for local builds; a push builds AGENT_SERVER_PLATFORMS ($PLATFORMS)." >&2
  exit 1
fi

# Bump version if requested
if [ "$BUMP" != false ]; then
  IFS='.' read -r MAJOR MINOR PATCH <<< "$VERSION"
  case $BUMP in
    patch) PATCH=$((PATCH + 1)) ;;
    minor) MINOR=$((MINOR + 1)); PATCH=0 ;;
    major) MAJOR=$((MAJOR + 1)); MINOR=0; PATCH=0 ;;
  esac
  VERSION="${MAJOR}.${MINOR}.${PATCH}"
  echo "$VERSION" > "$VERSION_FILE"
  TAG="$VERSION"
  IMAGE="${REPO}:${TAG}"
  echo "Bumped version to $VERSION"
fi

# OpenDeepResearch remains an image dependency.
git submodule update --init --recursive thes_mcp/third_party/odr

BUILD_CONTEXT=$(mktemp -d "${TMPDIR:-/tmp}/sciencehands-build.XXXXXX")
trap 'rm -rf "$BUILD_CONTEXT"' EXIT
# Never copy credentials into the build context. .dockerignore also excludes
# these; this keeps them off disk in the temp context too.
rsync -a --exclude .git --exclude .venv --exclude .claude \
  --exclude '*.env' --exclude '.env' --exclude '.env.*' --exclude '*.env.bak*' \
  --exclude '*.pem' --exclude '*.key' --exclude 'id_rsa*' --exclude 'id_ed25519*' \
  ./ "$BUILD_CONTEXT/"
DOCKERFILE="$BUILD_CONTEXT/docker/Dockerfile"

# Refuse to publish an image that carries credential files or a builder's local
# state. Earlier images shipped a secrets.env, and 1.9.0 a
# .claude/settings.local.json holding an LLM gateway key.
# The checks read a copy of /tmp/sciencehands taken from the image without
# running it, so checking another platform's image needs no emulation.
# Usage: check_no_secrets IMAGE PLATFORM
check_no_secrets() {
  if ! command -v gitleaks >/dev/null 2>&1; then
    echo "ERROR: gitleaks is required to push (brew install gitleaks); not pushing." >&2
    exit 1
  fi
  local tree container found
  tree=$(mktemp -d "${TMPDIR:-/tmp}/sciencehands-image-tree.XXXXXX")
  container=$(docker create --platform "$2" "$1")
  if ! docker cp -q "$container:/tmp/sciencehands" "$tree/"; then
    docker rm -f "$container" >/dev/null
    rm -rf "$tree"
    echo "ERROR: could not copy /tmp/sciencehands out of $1 ($2); not pushing." >&2
    exit 1
  fi
  docker rm -f "$container" >/dev/null

  found=$(find "$tree/sciencehands" \( -name "*.env" -o -name ".env" -o -name ".env.*" \
       -o -name "*.pem" -o -name "*.key" -o -name "id_rsa*" -o -name "id_ed25519*" \
       -o -name ".claude" -o -name "settings.local.json" -o -name "*.log" \) \
       ! -name "*.example" | sed "s|^$tree|/tmp|")
  if [ -n "$found" ]; then
    rm -rf "$tree"
    echo "ERROR: $1 ($2) contains credential-like or local files; not pushing:" >&2
    echo "$found" >&2
    exit 1
  fi

  # File names only catch known shapes; scan the contents too. gitleaks knows
  # generic API keys (the 1.9.0 key had no provider-specific shape).
  if ! gitleaks dir "$tree/sciencehands" --redact --no-banner; then
    rm -rf "$tree"
    echo "ERROR: gitleaks found possible secrets in $1 ($2):/tmp/sciencehands; not pushing." >&2
    exit 1
  fi
  rm -rf "$tree"
}

if [ "$PUSH" != true ]; then
  echo "Building $IMAGE${PLATFORM:+ for $PLATFORM}..."
  docker buildx build ${PLATFORM:+--platform "$PLATFORM"} --load \
    -f "$DOCKERFILE" -t "$IMAGE" "$BUILD_CONTEXT"
  echo "Done. Image: $IMAGE"
  exit 0
fi

# Push: build and check every platform locally, then publish them together
# under one tag. The publish step reuses the cached layers of the checked
# builds, from the same build context.
IFS=',' read -r -a PLATFORM_LIST <<< "$PLATFORMS"
for platform in "${PLATFORM_LIST[@]}"; do
  check_tag="${IMAGE}-check-${platform//\//-}"
  echo "Building $check_tag for $platform..."
  docker buildx build --platform "$platform" --load \
    -f "$DOCKERFILE" -t "$check_tag" "$BUILD_CONTEXT"
  check_no_secrets "$check_tag" "$platform"
  docker image rm "$check_tag" >/dev/null
done

echo "Pushing $IMAGE and ${REPO}:latest for $PLATFORMS..."
docker buildx build --platform "$PLATFORMS" --push \
  -f "$DOCKERFILE" -t "$IMAGE" -t "${REPO}:latest" "$BUILD_CONTEXT"
echo "Done. Pushed $IMAGE and ${REPO}:latest for $PLATFORMS"
