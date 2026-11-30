#!/bin/bash
set -e

#### Usage
## Dev: just rebuild with whatever the current version is to test development changes
# bash build.sh

## Dev: use a personal image name (no push needed)
# AGENT_SERVER_REPO=jwillard/agent-server-dev ./build.sh

## Publishing goes to GitHub Container Registry under the NLR-Theseus org.
## Log in once with a classic token that has the write:packages scope:
# echo "$TOKEN" | docker login ghcr.io -u <github-user> --password-stdin

## Release: bump patch and push (1.0.0 → 1.0.1)
# bash build.sh --patch --push

## Release: bump minor and push (1.0.0 → 1.1.0)
# bash build.sh --minor --push

## Release: specific tag override
# AGENT_SERVER_TAG=hotfix-123 ./build.sh --push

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

# Parse flags
PUSH=false
BUMP=false  # patch | minor | major
while [[ "$#" -gt 0 ]]; do
  case $1 in
    --push)   PUSH=true ;;
    --patch)  BUMP=patch ;;
    --minor)  BUMP=minor ;;
    --major)  BUMP=major ;;
    *) echo "Unknown flag: $1"; exit 1 ;;
  esac
  shift
done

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

echo "Building $IMAGE..."
docker build -f "$DOCKERFILE" -t "$IMAGE" "$BUILD_CONTEXT"

# Refuse to publish an image that carries credential files or a builder's local
# state. Earlier images shipped a secrets.env, and 1.9.0 a
# .claude/settings.local.json holding an LLM gateway key.
check_no_secrets() {
  local found
  found=$(docker run --rm --user root --entrypoint sh "$1" -c \
    'find /tmp/sciencehands \( -name "*.env" -o -name ".env" -o -name ".env.*" \
       -o -name "*.pem" -o -name "*.key" -o -name "id_rsa*" -o -name "id_ed25519*" \
       -o -name ".claude" -o -name "settings.local.json" -o -name "*.log" \) \
       ! -name "*.example" 2>/dev/null')
  if [ -n "$found" ]; then
    echo "ERROR: $1 contains credential-like or local files; not pushing:" >&2
    echo "$found" >&2
    exit 1
  fi

  # File names only catch known shapes; scan the contents too. gitleaks knows
  # generic API keys (the 1.9.0 key had no provider-specific shape).
  if ! command -v gitleaks >/dev/null 2>&1; then
    echo "ERROR: gitleaks is required to push (brew install gitleaks); not pushing." >&2
    exit 1
  fi
  local tree container
  tree=$(mktemp -d "${TMPDIR:-/tmp}/sciencehands-image-tree.XXXXXX")
  container=$(docker create "$1")
  docker cp -q "$container:/tmp/sciencehands" "$tree/"
  docker rm -f "$container" >/dev/null
  if ! gitleaks dir "$tree/sciencehands" --redact --no-banner; then
    rm -rf "$tree"
    echo "ERROR: gitleaks found possible secrets in $1:/tmp/sciencehands; not pushing." >&2
    exit 1
  fi
  rm -rf "$tree"
}

if [ "$PUSH" = true ]; then
  check_no_secrets "$IMAGE"
  echo "Pushing $IMAGE..."
  docker push "$IMAGE"
  # Also tag and push as latest
  docker tag "$IMAGE" "${REPO}:latest"
  docker push "${REPO}:latest"
  echo "Pushed $IMAGE and tagged as latest"
fi

echo "Done. Image: $IMAGE"