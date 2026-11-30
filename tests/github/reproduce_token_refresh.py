"""Opt-in live reproduction of #199 without waiting for token expiry.

From the repository root, with the App installed on an existing test repository:

    export SCIENCEHANDS_GH_APP_CLIENT_ID=...
    export SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH=/path/to/app.pem
    .venv/bin/python tests/github/reproduce_token_refresh.py --live --repo OWNER/REPO

Requires git, gh, and the project's Python environment. No repository is created,
modified remotely, or deleted. Only freshly minted test tokens are revoked. The
auth directory, Git configuration, gh configuration, and clone are temporary.

This models the runner's credential-bearing clone and startup environment
snapshot; it does not launch an SDK terminal, Docker container, or LLM agent.
Exit 0 means both stale-credential failures AND their recovery were reproduced.
Exit 1 means the reproduction was inconclusive, failed, or cleanup failed.
"""

from __future__ import annotations

import argparse
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import requests

from sciencehands.app.gh_app_auth import InstallationTokenManager, write_token_file


def probe(label, command, env, *, expect_auth_failure=False):
    result = subprocess.run(
        command, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True, timeout=90, check=False,
    )
    if expect_auth_failure:
        output = result.stdout.lower()
        if result.returncode == 0:
            raise RuntimeError(f"{label}: unexpectedly succeeded; failure not reproduced")
        if not any(message in output for message in (
            "authentication failed", "invalid username or token", "bad credentials", "http 401",
        )):
            raise RuntimeError(f"{label}: not an authentication failure (exit {result.returncode})")
        print(f"PASS: {label} rejected the revoked token")
    elif result.returncode:
        raise RuntimeError(f"{label}: failed (exit {result.returncode}); output withheld to protect tokens")
    else:
        print(f"PASS: {label}")


def revoke(token):
    response = requests.delete(
        "https://api.github.com/installation/token",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        timeout=20, allow_redirects=False,
    )
    if response.status_code not in (204, 401):
        raise RuntimeError(f"Token revocation failed (HTTP {response.status_code})")


def reproduce(repo, root):
    manager = InstallationTokenManager.from_env(repo=repo)
    if manager is None:
        raise RuntimeError("Set SCIENCEHANDS_GH_APP_CLIENT_ID and SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH")
    home = root / "home"
    home.mkdir()
    token_file = root / "auth" / "gh_token"
    checkout = root / "checkout"
    env = {
        name: os.environ[name] for name in (
            "PATH", "SYSTEMROOT", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
            "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy",
        ) if name in os.environ
    }
    env.update({
        "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"),
        "GH_CONFIG_DIR": str(home / ".config" / "gh"), "GH_HOST": "github.com",
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": str(home / ".gitconfig"),
        "GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1", "GH_PAGER": "cat",
        "GH_NO_UPDATE_NOTIFIER": "1", "SCIENCEHANDS_GH_TOKEN_FILE": str(token_file),
    })
    tokens = []
    revoked = set()
    try:
        original = manager.current()
        tokens.append(original)
        write_token_file(token_file, original)
        env.update(GH_TOKEN=original, GITHUB_TOKEN=original)
        helper = (
            "!f() { echo username=x-access-token; "
            f"echo password=$(cat {shlex.quote(str(token_file))}); }}; f"
        )
        probe("configure rotating helper", ["git", "config", "--global", "credential.helper", helper], env)
        probe("initial clone", [
            "git", "clone", "--depth=1",
            f"https://x-access-token:{original}@github.com/{repo}.git", str(checkout),
        ], env)
        gh_command = ["gh", "api", f"repos/{repo}", "--jq", ".full_name"]
        probe("initial gh", gh_command, env)

        replacement = manager.current(force=True)
        if replacement == original:
            raise RuntimeError("GitHub did not return a distinct replacement token")
        tokens.append(replacement)
        write_token_file(token_file, replacement)
        fresh_env = {**env, "GH_TOKEN": replacement, "GITHUB_TOKEN": replacement}
        probe("replacement token is valid", gh_command, fresh_env)
        revoke(original)
        revoked.add(original)
        print("Rotated the isolated token file and revoked token A; startup environment remains unchanged.")

        fetch_command = ["git", "-C", str(checkout), "fetch", "--quiet"]
        probe("stale git remote", fetch_command, env, expect_auth_failure=True)
        probe("stale gh", gh_command, env, expect_auth_failure=True)
        probe("remove embedded credentials", [
            "git", "-C", str(checkout), "remote", "set-url", "origin",
            f"https://github.com/{repo}.git",
        ], env)
        probe("git recovery via rotating helper", fetch_command, env)
        probe("fresh gh", gh_command, fresh_env)
        print("REPRODUCED #199: stale credentials failed; token-file recovery succeeded.")
        return 0
    finally:
        cleanup_failed = False
        for token in tokens:
            if token in revoked:
                continue
            try:
                revoke(token)
                revoked.add(token)
            except Exception:
                cleanup_failed = True
                print("ERROR: could not revoke a test token; it remains valid until expiry.", file=sys.stderr)
        if cleanup_failed:
            raise RuntimeError("Test-token cleanup failed")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", required=True, help="Existing test repository: OWNER/REPO")
    parser.add_argument("--live", action="store_true", help="Allow minting and revoking isolated test tokens")
    args = parser.parse_args(argv)
    if not args.live:
        parser.error("--live is required: this script mints and revokes GitHub App test tokens")
    if not re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+", args.repo) or args.repo.split("/")[1] in (".", ".."):
        parser.error("--repo must be OWNER/REPO")
    for command in ("git", "gh"):
        if not shutil.which(command):
            parser.error(f"{command} must be installed")
    try:
        with tempfile.TemporaryDirectory(prefix="sciencehands-token-repro-") as directory:
            return reproduce(args.repo, Path(directory))
    except RuntimeError as error:
        print(f"ERROR: {error}", file=sys.stderr)
    except Exception as error:
        print(f"ERROR: {type(error).__name__}; details withheld to protect credentials", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())