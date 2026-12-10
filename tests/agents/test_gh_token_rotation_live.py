"""Run with --run-integration, SCIENCEHANDS_LIVE_GH_REPO and SCIENCEHANDS_AGENT_SERVER_IMAGE set."""

from __future__ import annotations

import json
import os
import subprocess
import uuid

import pytest
import requests

from sciencehands.app.gh_app_auth import InstallationTokenManager
from tests.live_support import DEFAULT_LIVE_GH_REPO, ensure_live_repo_accessible


def _revoke_installation_token(token: str) -> None:
    response = requests.delete(
        "https://api.github.com/installation/token",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        timeout=20,
        allow_redirects=False,
    )
    if response.status_code not in (204, 401):
        raise RuntimeError(f"Token revocation failed (HTTP {response.status_code})")


pytestmark = [pytest.mark.integration, pytest.mark.docker, pytest.mark.network]

CONTAINER_CHECK = r'''
import json
import os
import shlex
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

import requests

# 1. Isolate configuration and use a writable cwd before importing the runner's file logger.
with tempfile.TemporaryDirectory(prefix="gh-rotation-live-") as directory:
    os.chdir(directory)
    os.environ["HOME"] = directory
    os.environ["XDG_CONFIG_HOME"] = directory + "/.config"
    os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
    os.environ["GIT_CONFIG_GLOBAL"] = directory + "/.gitconfig"
    os.environ["GIT_TERMINAL_PROMPT"] = "0"
    os.environ["GH_PROMPT_DISABLED"] = "1"
    os.environ["GH_NO_UPDATE_NOTIFIER"] = "1"
    from sciencehands.app import base_runner
    from sciencehands.app.gh_app_auth import write_token_file
    from openhands.sdk.conversation.secret_registry import SecretRegistry
    from openhands.tools.terminal.definition import TerminalAction
    from openhands.tools.terminal.impl import TerminalExecutor

    # 2. Receive tokens over stdin so they never appear in Docker's command arguments.
    data = json.loads(input())
    original, replacement, repo = data["original"], data["replacement"], data["repo"]
    token_file = Path(directory) / "auth" / "gh_token"
    write_token_file(token_file, original)
    base_runner.CONTAINER_GH_TOKEN_FILE = str(token_file)
    os.environ.update(GH_TOKEN=original, GITHUB_TOKEN=original)

    def execute(command):
        result = subprocess.run(["bash", "-c", command], capture_output=True, text=True, timeout=60)
        return SimpleNamespace(exit_code=result.returncode, stdout=result.stdout)

    # 3. Match runner setup without requiring an LLM, elevated privileges, or a modified SDK.
    base_runner._install_gh_token_wrapper(SimpleNamespace(execute_command=execute))
    helper = "!f() { echo username=x-access-token; echo password=$(cat " + shlex.quote(str(token_file)) + "); }; f"
    result = execute("git config --global credential.helper " + shlex.quote(helper))
    assert result.exit_code == 0, "Could not configure Git helper"
    clean_url = "https://github.com/" + repo + ".git"
    result = execute("git clone --quiet --depth=1 " + shlex.quote(clean_url) + " checkout")
    assert result.exit_code == 0, "Clean clone failed; output withheld"
    # 4. Keep the SDK's startup secrets stale and let it select the image's actual terminal backend.
    registry = SecretRegistry()
    registry.update_secrets({"GH_TOKEN": original, "GITHUB_TOKEN": original})
    conversation = SimpleNamespace(state=SimpleNamespace(secret_registry=registry))
    executor = TerminalExecutor(working_dir=directory)
    try:
        def check(command):
            observation = executor(TerminalAction(command=command, timeout=60), conversation)
            assert observation.exit_code == 0, "Terminal command failed; output withheld"
            return observation.text

        # 5. Establish valid startup authentication before changing anything in the same shell.
        query = "gh api " + shlex.quote("repos/" + repo) + " --jq .full_name"
        assert repo in check(query), "Initial gh call did not return repository"
        # 6. Atomic replacement followed by revocation simulates expiry without waiting an hour.
        write_token_file(token_file, replacement)
        response = requests.delete(
            "https://api.github.com/installation/token",
            headers={"Authorization": "Bearer " + original}, timeout=20,
            allow_redirects=False,
        )
        assert response.status_code == 204, "Could not revoke original test token"
        assert repo in check(query), "gh failed after rotation"
        # 7. Mentioning secret names makes the SDK re-inject A; the wrapper must still supply B.
        injection_query = 'test -n "$GH_TOKEN" && test -n "$GITHUB_TOKEN" && ' + query
        assert repo in check(injection_query), "gh failed after static secret injection"
        # 8. Git must use the rotating helper rather than a token persisted in its remote URL.
        check("git -C checkout fetch --quiet")
        urls = check("git -C checkout config --get-regexp 'remote\\..*url'")
        assert clean_url in urls and original not in urls and replacement not in urls
        print("LIVE_OK: backend=" + type(executor.session.terminal).__name__ + "; Git and gh survived token revocation and static secret injection", flush=True)
    finally:
        # Close the persistent terminal even if an assertion interrupts the container script.
        executor.close()
'''


def test_live_container_git_and_gh_survive_app_token_rotation():
    # 1. Require explicit live targets; ordinary test runs must not mint GitHub credentials.
    repo = os.getenv("SCIENCEHANDS_LIVE_GH_REPO", DEFAULT_LIVE_GH_REPO)
    image = os.getenv("SCIENCEHANDS_AGENT_SERVER_IMAGE")
    if not image:
        pytest.skip("Set SCIENCEHANDS_AGENT_SERVER_IMAGE")
    ensure_live_repo_accessible(repo)
    manager = InstallationTokenManager.from_env(repo=repo)
    if manager is None:
        pytest.skip("GitHub App credentials are required")
    # 2. Reject stale images before minting tokens; /tmp avoids the image's unwritable default cwd.
    preflight = subprocess.run(
        ["docker", "run", "--rm", "--workdir", "/tmp", "--entrypoint",
         "/agent-server/.venv/bin/python", image, "-c",
         "from sciencehands.app import base_runner; assert hasattr(base_runner, '_install_gh_token_wrapper')"],
        capture_output=True, text=True, timeout=90,
    )
    assert preflight.returncode == 0, "Image preflight failed: " + preflight.stderr[-2000:]
    revoke = _revoke_installation_token

    tokens = []
    name = "sciencehands-gh-rotation-" + uuid.uuid4().hex
    try:
        # 3. Mint independent test credentials without touching any running daemon's token file.
        original = manager.current()
        tokens.append(original)
        replacement = manager.current(force=True)
        if replacement == original:
            raise RuntimeError("Replacement token must differ")
        tokens.append(replacement)
        # 4. Exercise the image's installed code with no host source overlay or real-agent session.
        result = subprocess.run(
            ["docker", "run", "--rm", "-i", "--name", name, "--workdir", "/tmp",
             "--entrypoint", "/agent-server/.venv/bin/python", image, "-c", CONTAINER_CHECK],
            input=json.dumps({"original": original, "replacement": replacement, "repo": repo}) + "\n",
            capture_output=True, text=True, timeout=240,
        )
        # 5. Redact both tokens before surfacing container output in pytest failure reports.
        output = result.stdout + result.stderr
        for token in tokens:
            output = output.replace(token, "[REDACTED]")
        assert result.returncode == 0, output[-6000:]
        assert "LIVE_OK:" in result.stdout, output[-6000:]
        print(next(line for line in result.stdout.splitlines() if line.startswith("LIVE_OK:")))
    finally:
        # 6. Revoke every minted token even if container execution, assertions, or removal fail.
        cleanup_errors = []
        try:
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            cleanup_errors.append("The isolated test container could not be cleaned up")
        for token in tokens:
            try:
                revoke(token)
            except Exception:
                cleanup_errors.append("A test token could not be revoked and may remain valid until expiry")
        if cleanup_errors:
            raise RuntimeError("; ".join(cleanup_errors))