#!/usr/bin/env bash
set -euo pipefail

usage() {
    echo "Usage: bash install.sh --repo OWNER/REPO [--host HOSTNAME] [--org APP_OWNER]"
    echo "A standalone installer clones ScienceHands main into ./sh. Inside a checkout, run its own ./install.sh."
    echo "--host selects the GitHub server (default: github.com). --org selects the owner of any Apps you create."
}
die() { echo "install: $*" >&2; exit 1; }
ask() {
    printf '%s ' "$1" >&2
    IFS= read -r answer || die "Input ended; stopping."
}
confirm() {
    ask "$1 [y/N]"
    [[ $answer == y || $answer == Y || $answer == yes || $answer == YES ]]
}

# Parse the whole installer before executing it when streamed to bash -s.
main() {
repo= org= host=github.com
while (($#)); do
    case "$1" in
        --repo) repo=${2:?Missing --repo value}; shift 2 ;;
        --host) host=${2:?Missing --host value}; shift 2 ;;
        --org) org=${2:?Missing --org value}; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; die "Unknown argument: $1" ;;
    esac
done
[[ $repo =~ ^[[:alnum:]][[:alnum:]-]*/[[:alnum:]_.-]+$ ]] || die "Use --repo OWNER/REPO."
[[ $host =~ ^[a-zA-Z0-9]([a-zA-Z0-9.-]*[a-zA-Z0-9])?$ ]] || die "Use a bare hostname, not a URL."
host=$(printf '%s' "$host" | tr '[:upper:]' '[:lower:]')
for cmd in git gh docker tmux uv; do
    command -v "$cmd" >/dev/null || die "Install $cmd first (see docs/installation.md)."
done
docker info >/dev/null || die "Docker must be running and accessible."
if [[ -z ${BASH_SOURCE[0]:-} ]]; then
    exec </dev/tty || die "Streamed setup needs an interactive terminal."
fi
script_dir=
if [[ -n ${BASH_SOURCE[0]:-} ]]; then
    script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
fi
if [[ -n $script_dir && -e $script_dir/.git && -f $script_dir/sciencehands/settings.py && -f $script_dir/uv.lock ]]; then
    cd -- "$script_dir"
else
    [[ ! -e sh && ! -L sh ]] || die "$PWD/sh already exists; run its install.sh if it is your ScienceHands checkout, or choose another directory."
    gh repo clone https://github.com/NLR-Theseus/sciencehands.git ./sh -- --branch main
    cd -- ./sh
fi
target="$host/$repo"
login=$(gh api --hostname "$host" user --jq .login) || die "Log in with gh auth login --hostname $host."
state=$(gh repo view "$target" --json hasDiscussionsEnabled,viewerPermission \
    --jq '[.hasDiscussionsEnabled, .viewerPermission] | @tsv')
case "$state" in
    true$'\t'*) ;;
    false$'\t'ADMIN)
        confirm "Enable GitHub Discussions on $target as @$login?" ||
            die "No repository settings changed. Enable Discussions before continuing."
        gh repo edit "$target" --enable-discussions
        ;;
    false$'\t'*) die "Ask an administrator to enable Discussions on $target, then rerun." ;;
    *) die "Cannot determine Discussions status on $target." ;;
esac

git submodule update --init --recursive
uv sync --locked --extra proxy
export VIRTUAL_ENV="$PWD/.venv"
export PATH="$VIRTUAL_ENV/bin:$PATH"
sh_cli=.venv/bin/sciencehands
export SCIENCEHANDS_GITHUB_HOST="$host" GH_HOST="$host"
echo "LiteLLM: use an existing proxy, or set up a new local proxy?"
ask "Choose existing or new [existing]:"
proxy_mode=${answer:-existing}
config=
case "$proxy_mode" in
existing)
    ask "Path to the existing proxy's config.yaml (Enter to leave the catalog setting unchanged):"
    config=$answer
    ;;
new)
    config=litellm/config.yaml
    if [[ ! -e $config ]]; then
        (umask 077; set -C; cat litellm/example.config.yaml > "$config")
    fi
    echo "Configure $PWD/$config in your editor. Set provider credentials, model aliases and a private master_key."
    confirm "Is the proxy config ready?" || die "Finish the config, then rerun."
    echo "Use 127.0.0.1 for Docker Desktop. For native Linux Docker, use the bridge gateway (see installation guide)."
    ask "Proxy bind address [127.0.0.1]:"
    bind=${answer:-127.0.0.1}
    tmux new-session -d -s sciencehands-proxy -c "$PWD" \
        .venv/bin/litellm --config "$config" --host "$bind"
    echo "Proxy session: tmux attach -t sciencehands-proxy. The init health check will test the endpoint."
    ;;
*) die "Choose existing or new." ;;
esac
if [[ -n $config ]]; then
    config=$(.venv/bin/python - "$config" <<'PY'
import sys
from pathlib import Path
from sciencehands import settings

path = Path(sys.argv[1]).expanduser().resolve()
if not settings.litellm_model_names(path):
    sys.exit(f"No readable LiteLLM model catalog at {path}.")
settings.update_env_file(settings.user_env_file(), {settings.LITELLM_CONFIG_ENV: str(path)})
print(path)
PY
    )
    export SCIENCEHANDS_LITELLM_CONFIG="$config"
    echo "Saved model catalog path in host settings: $config"
fi

create_app() {
    if [[ -n $org ]]; then
        "$sh_cli" github-app create --host "$host" --org "$org" "$@"
    else
        "$sh_cli" github-app create --host "$host" "$@"
    fi
}
ask "GitHub App: create, join, or existing (already configured)?"
case "$answer" in
    create)
        create_app
        unset SCIENCEHANDS_GH_APP_CLIENT_ID SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH \
            SCIENCEHANDS_APP_SLUG SCIENCEHANDS_GH_APP_INSTALLATION_ID
        echo "Using the new App settings for this installer run; your parent shell is unchanged."
        confirm "Have you installed the App on $target using the browser link?" ||
            die "Install the App before continuing; select existing when rerunning."
        ;;
    join)
        ask "Path to team's env file [default: ~/.team-app.env]"
        shared=${answer:-"$HOME/.team-app.env"}
        # join uses the host in the shared file, not the environment.
        shared_info=$(.venv/bin/python - "$shared" <<'PY'
import sys
from pathlib import Path
from sciencehands.github_host import HOST_ENV, normalize_host
from sciencehands.settings import read_env_file

path = Path(sys.argv[1]).expanduser()
if not path.is_file():
    sys.exit(f"No shared settings file at {path}")
values = read_env_file(path)
print(normalize_host(values.get(HOST_ENV)),
      int(bool(values.get("SCIENCEHANDS_TEAM_RUNS_ON"))),
      int(bool(values.get("SCIENCEHANDS_TEAM_RENDER_APP_ID"))))
PY
        )
        read -r shared_host shared_runner shared_renderer <<< "$shared_info"
        [[ $shared_host == "$host" ]] || die "Shared App settings are for $shared_host, not $host."
        ask "Path to private key (.pem):"
        "$sh_cli" github-app join "$shared" --key "$answer"
        unset SCIENCEHANDS_GH_APP_CLIENT_ID SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH \
            SCIENCEHANDS_APP_SLUG SCIENCEHANDS_GH_APP_INSTALLATION_ID
        if [[ $shared_runner == 1 ]]; then unset SCIENCEHANDS_TEAM_RUNS_ON; fi
        if [[ $shared_renderer == 1 ]]; then unset SCIENCEHANDS_TEAM_RENDER_APP_ID; fi
        echo "Using the joined App settings for this installer run; your parent shell is unchanged."
        ;;
    existing)
        confirm "Are the already configured App credentials for $host?" ||
            die "Use create or join with an App for $host."
        "$sh_cli" config set SCIENCEHANDS_GITHUB_HOST "$host"
        ;;
    *) die "Choose create, join or existing." ;;
esac
echo "Using an existing Team Renderer App? Press Enter to skip creation."
if confirm "Create and provision a NEW Team Renderer App for $target?"; then
    create_app --renderer --repo "$repo"
    unset SCIENCEHANDS_TEAM_RENDER_APP_ID
    echo "Using the new renderer App ID for this installer run; your parent shell is unchanged."
else
    render_app_id=$(.venv/bin/python - <<'PY'
from sciencehands import settings

value = settings.resolve().values.get("SCIENCEHANDS_TEAM_RENDER_APP_ID")
print(value.value if value else "")
PY
    )
    if [[ -z $render_app_id ]]; then
        ask "Existing renderer App ID (not the installation ID):"
        [[ $answer =~ ^[1-9][0-9]*$ ]] || die "Expected a numeric renderer App ID."
        "$sh_cli" config set SCIENCEHANDS_TEAM_RENDER_APP_ID "$answer"
    fi
    echo "If the renderer already covers $target, leave the next prompt blank."
    echo "If it covers only selected repos, open its Configure page and use the installation ID at the end of the URL (not the App ID)."
    echo "If it hasn't been installed on the account yet, install the existing App on $target in GitHub first."
    ask "Existing renderer installation ID to grant access to $target [skip]:"
    installation_id=$answer
    if [[ -n $installation_id ]]; then
        [[ $installation_id =~ ^[1-9][0-9]*$ ]] || die "Expected a numeric installation ID."
        repo_id=$(gh api --hostname "$host" "repos/$repo" --jq .id)
        [[ $repo_id =~ ^[1-9][0-9]*$ ]] || die "Could not resolve the repository ID for $target."
        if confirm "Grant installation $installation_id access to $target as @$login?"; then
            gh api --hostname "$host" --method PUT \
                "user/installations/$installation_id/repositories/$repo_id" ||
                die "Could not add $target. Ask the installation owner to add it on the renderer's Configure page."
            echo "GitHub accepted the repository grant."
        else
            echo "Warning: the renderer may be unable to update team files unless it already has access or someone grants it later." >&2
            confirm "Continue without granting renderer access?" ||
                die "Setup stopped. Grant the renderer access before rerunning, or confirm to continue without it."
        fi
    fi
    echo "Separately, ensure $target can access the TEAM_RENDER_APP_ID and TEAM_RENDER_APP_PRIVATE_KEY Actions secrets."
fi

"$sh_cli" init --repo "$repo"
echo "After startup, review and merge the team-setup PR if created, then mention @sciencehands on an issue."
if confirm "Start ScienceHands for $target in this terminal now?"; then
    exec "$sh_cli" start --repo "$repo"
fi
echo "To start later, run: $PWD/$sh_cli start --repo $repo"
}

main "$@"
