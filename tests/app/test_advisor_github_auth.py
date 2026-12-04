"""The advisor's GitHub identity, and the rotating-token lookup it suppresses.

`load_github_token()` resolves the daemon's rotating GitHub App installation
token BEFORE the environment. That file holds the *bot's* token, so an advisor
running as its own GitHub identity posted as the bot whenever the file was
fresh, and as itself once the file aged past `STALE_TOKEN_FILE_S` — the same
tool alternating authorship on file mtime.
"""

from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from sciencehands import github as gh_mod
from sciencehands.common import load_yaml
from sciencehands.mcp_config import build_mcp_config_agent
from sciencehands.app import app as app_mod
from sciencehands.app import base_runner
from sciencehands.app.gh_app_auth import publish_agent_token, write_token_file
from sciencehands.app.base_runner import (
    CONTAINER_GH_TOKEN_FILE,
    NO_ROTATING_TOKEN_FILE,
    resolve_github_auth,
)

ADVISOR = "simulated_research_advisor"
BOT = "ghs_bot_installation_token"
PAT = "ghp_advisor_personal_token"

CONFIG_DIR = (
    Path(__file__).parents[2]
    / "sciencehands"
    / "agents"
    / "config"
    / "simulated_research_advisor"
)
ADVISOR_CONFIGS = (
    "level1_auto_approve.yaml",
    "level2_auto_approve_with_persona.yaml",
    "level3_pr_review_with_persona.yaml",
)


@pytest.fixture
def auth_dir(tmp_path):
    """A host auth dir carrying a published rotating token (App auth active)."""
    d = tmp_path / ".sciencehands_auth"
    d.mkdir()
    (d / "gh_token").write_text(BOT)
    return d


def test_advisor_pat_suppresses_rotation(auth_dir):
    """The whole bug: a live rotating token must not win over the advisor's PAT."""
    auth = resolve_github_auth(ADVISOR, BOT, f"  {PAT}\n", auth_dir)

    assert auth.token == PAT
    assert auth.advisor_identity is True
    assert auth.app_auth is False, "must not mount the bot's rotating token dir"
    assert auth.token_file == NO_ROTATING_TOKEN_FILE


@pytest.mark.parametrize("advisor_token", [None, "   "])
def test_advisor_without_pat_keeps_rotation_and_warns(auth_dir, advisor_token):
    """The fallback runs as the bot, whose App token expires in ~1h."""
    auth = resolve_github_auth(ADVISOR, BOT, advisor_token, auth_dir)

    assert auth.token == BOT
    assert auth.advisor_identity is False
    assert auth.app_auth is True
    assert auth.token_file == CONTAINER_GH_TOKEN_FILE
    assert "HUMAN_ADVISOR_GH_TOKEN" in (auth.warning or "")


def test_other_roles_keep_rotation(auth_dir):
    """Only the advisor opts out, and never on someone else's behalf."""
    auth = resolve_github_auth("coadvisor", BOT, PAT, auth_dir)

    assert auth.token == BOT
    assert auth.app_auth is True
    assert auth.token_file == CONTAINER_GH_TOKEN_FILE
    assert auth.warning is None


@pytest.fixture
def runner_git_commands(tmp_path, monkeypatch):
    import openhands.sdk
    import openhands.workspace

    def capture(agent_name, rotating, advisor_token=None, git_only=True):
        auth_dir = tmp_path / "auth"
        auth_dir.mkdir(exist_ok=True)
        if rotating:
            publish_agent_token(auth_dir, BOT)
        else:
            (auth_dir / "gh_token").unlink(missing_ok=True)
        monkeypatch.setenv("SCIENCEHANDS_AUTH_DIR", str(auth_dir))
        monkeypatch.setenv("GH_TOKEN", BOT if rotating else PAT)
        monkeypatch.setenv("LLM_API_KEY", "test-key")
        monkeypatch.setenv("LLM_MODEL", "test-model")
        if advisor_token:
            monkeypatch.setenv("HUMAN_ADVISOR_GH_TOKEN", advisor_token)
        else:
            monkeypatch.delenv("HUMAN_ADVISOR_GH_TOKEN", raising=False)
        monkeypatch.setattr(base_runner, "_find_free_port", lambda port, **kwargs: port)
        monkeypatch.setattr(base_runner, "load_yaml", lambda path: {"heartbeat_mode": "dynamic"})
        monkeypatch.setattr(base_runner, "_should_bootstrap_team", lambda *args: False)
        monkeypatch.setattr(base_runner, "_probe_llm_api", lambda *args: None)
        monkeypatch.setattr(base_runner, "_developer_overlay_resources", lambda: ("/package", []))
        monkeypatch.setattr(base_runner, "_agent_spec_fields", lambda **kwargs: {})
        monkeypatch.setattr(base_runner, "_conversation_persistence", lambda *args: (None, None))
        secrets = tmp_path / "secrets.env"
        secrets.write_text("")
        monkeypatch.setattr(base_runner.settings, "secrets_env_file", lambda: secrets)
        host_tmp = tmp_path / "host-tmp"
        host_tmp.mkdir(exist_ok=True)
        monkeypatch.setattr(base_runner.tempfile, "mkdtemp", lambda **kwargs: str(host_tmp))
        monkeypatch.setattr(openhands.sdk, "LLM", MagicMock())
        commands = []

        class CloneReached(Exception):
            pass

        def execute(command):
            commands.append(command)
            if command.startswith("git clone "):
                raise CloneReached
            return SimpleNamespace(
                exit_code=0, stdout="/usr/bin/gh\n" if command == "command -v gh" else "",
            )

        workspace = MagicMock()
        workspace._container_id = "test-container-id"
        workspace.execute_command.side_effect = execute
        factory = MagicMock()
        factory.return_value.__enter__.return_value = workspace
        monkeypatch.setattr(openhands.workspace, "DockerWorkspace", factory)
        with pytest.raises(CloneReached):
            base_runner.run_agent_session(
                repo="test/project", initial_trigger=None, agent_role_config="default.yaml",
                execution_environment="default", workspace_dir=str(tmp_path),
                inbox_dir=str(tmp_path / "inbox"), agent_name=agent_name,
            )
        mounts = factory.call_args.kwargs["volumes"]
        expected_mount = f"{auth_dir / 'container'}:{base_runner.CONTAINER_AUTH_DIR}:ro"
        assert (expected_mount in mounts) == (
            rotating and not (agent_name == ADVISOR and advisor_token)
        )
        if git_only:
            return [command for command in commands if command.startswith("git ") or ".git-credentials" in command]
        return commands

    return capture


@pytest.mark.parametrize("agent_name", ["coadvisor", "cosolver"])
def test_app_auth_clones_without_embedded_credentials(runner_git_commands, agent_name):
    commands = runner_git_commands(agent_name, rotating=True)
    assert commands[-1] == "git clone https://github.com/test/project.git /workspace/project/project 2>&1"
    assert "credential.helper" in commands[0]
    assert CONTAINER_GH_TOKEN_FILE in commands[0]
    assert all(BOT not in command for command in commands)
    assert all("credential.helper store" not in command for command in commands)
    assert all(".git-credentials" not in command for command in commands)


@pytest.mark.parametrize(
    ("agent_name", "rotating", "advisor_token"),
    [("coadvisor", False, None), (ADVISOR, True, PAT)],
)
def test_pat_git_setup_is_unchanged(runner_git_commands, agent_name, rotating, advisor_token):
    commands = runner_git_commands(agent_name, rotating, advisor_token)
    assert commands[0] == "git config --global credential.helper store"
    assert commands[1] == f"echo 'https://x-access-token:{PAT}@github.com' > ~/.git-credentials"
    assert commands[-1] == f"git clone https://x-access-token:{PAT}@github.com/test/project.git /workspace/project/project 2>&1"


@pytest.mark.parametrize(
    ("agent_name", "rotating", "advisor_token", "installed"),
    [("coadvisor", True, None, True), ("cosolver", True, None, True),
     ("coadvisor", False, None, False), (ADVISOR, True, PAT, False)],
)
def test_runner_installs_gh_wrapper_only_for_app_auth(
    runner_git_commands, agent_name, rotating, advisor_token, installed
):
    commands = runner_git_commands(agent_name, rotating, advisor_token, git_only=False)
    assert ("command -v gh" in commands) is installed
    assert any(".sciencehands/bin/gh" in command for command in commands) is installed


@pytest.fixture
def gh_wrapper(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    binary_dir = tmp_path / "real gh's bin"
    binary_dir.mkdir()
    real_gh = binary_dir / "gh"
    real_gh.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$GH_TOKEN" "$GITHUB_TOKEN" "$@"\n'
        'exit "${GH_TEST_EXIT:-0}"\n'
    )
    real_gh.chmod(0o700)
    token_file = tmp_path / "auth" / "gh_token"
    write_token_file(token_file, "token-A")
    monkeypatch.setattr(base_runner, "CONTAINER_GH_TOKEN_FILE", str(token_file))
    env = {
        "HOME": str(home), "PATH": str(binary_dir) + os.pathsep + os.environ["PATH"],
        "GH_TOKEN": "stale", "GITHUB_TOKEN": "stale",
    }

    def execute(command):
        result = subprocess.run(
            ["bash", "-c", command], env=env, capture_output=True, text=True, timeout=10,
        )
        return SimpleNamespace(exit_code=result.returncode, stdout=result.stdout)

    base_runner._install_gh_token_wrapper(SimpleNamespace(execute_command=execute))
    return home, token_file, real_gh, env


def test_gh_wrapper_refreshes_tokens_and_preserves_arguments(gh_wrapper):
    home, token_file, real_gh, env = gh_wrapper
    original_binary = real_gh.read_bytes()
    for expected in ("token-A", "token-B"):
        write_token_file(token_file, expected)
        result = subprocess.run(
            ["bash", "-c", 'source "$HOME/.bashrc"; gh "$@"', "test", "pr list", "$literal"],
            env={**env, "GH_TEST_EXIT": "17"}, capture_output=True, text=True, timeout=10,
        )
        assert result.returncode == 17
        assert result.stdout.splitlines() == [expected, expected, "pr list", "$literal"]
    assert real_gh.read_bytes() == original_binary
    assert 'export PATH="$HOME/.sciencehands/bin:$PATH"' in (home / ".bashrc").read_text()


@pytest.mark.parametrize("token_available", [True, False])
def test_gh_wrapper_overrides_explicit_credentials_and_warns(gh_wrapper, monkeypatch, token_available):
    home, token_file, _, env = gh_wrapper
    if not token_available:
        token_file.unlink()
    explicit = {
        **env, "PATH": str(home / ".sciencehands" / "bin") + os.pathsep + env["PATH"],
        "GH_TOKEN": "admin", "GITHUB_TOKEN": "other", "GH_TEST_EXIT": "17",
    }
    original = explicit.copy()
    original_exists = Path.exists
    monkeypatch.setattr(Path, "exists", lambda path: str(path) == "/.dockerenv" or original_exists(path))
    with pytest.warns(RuntimeWarning, match="overrides explicit GitHub credentials"):
        result = gh_mod.gh(["pr list", "$literal"], env=explicit, quiet=True)
    if token_available:
        assert result.returncode == 17
        assert result.stdout.splitlines() == ["token-A", "token-A", "pr list", "$literal"]
    else:
        assert result.returncode != 0
        assert result.stdout == ""
    assert explicit == original


@pytest.mark.parametrize("state", ["missing", "empty", "unreadable"])
def test_gh_wrapper_fails_closed(gh_wrapper, state):
    home, token_file, _, env = gh_wrapper
    if state == "missing":
        token_file.unlink()
    elif state == "empty":
        token_file.write_text("")
    else:
        token_file.unlink()
        token_file.mkdir()
    result = subprocess.run(
        [str(home / ".sciencehands" / "bin" / "gh"), "pr", "list"],
        env=env, capture_output=True, text=True, timeout=10,
    )
    assert result.returncode != 0
    assert result.stdout == ""
    assert "GitHub App token" in result.stderr


@pytest.mark.parametrize("result", [
    SimpleNamespace(exit_code=1, stdout=""),
    SimpleNamespace(exit_code=0, stdout="gh\n"),
])
def test_gh_wrapper_rejects_missing_or_nonabsolute_binary(result):
    workspace = MagicMock()
    workspace.execute_command.return_value = result
    with pytest.raises(RuntimeError, match="gh"):
        base_runner._install_gh_token_wrapper(workspace)
    workspace.execute_command.assert_called_once_with("command -v gh")


def test_gh_wrapper_install_failure_stops_setup():
    workspace = MagicMock()
    workspace.execute_command.side_effect = [
        SimpleNamespace(exit_code=0, stdout="/usr/bin/gh\n"),
        SimpleNamespace(exit_code=1, stdout=""),
    ]
    with pytest.raises(RuntimeError, match="install"):
        base_runner._install_gh_token_wrapper(workspace)


@pytest.mark.integration
def test_gh_wrapper_survives_rotation_and_sdk_secret_injection(gh_wrapper, monkeypatch):
    from openhands.sdk.conversation.secret_registry import SecretRegistry
    from openhands.tools.terminal.definition import TerminalAction
    from openhands.tools.terminal.impl import TerminalExecutor

    home, token_file, _, env = gh_wrapper
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    registry = SecretRegistry()
    registry.update_secrets({"GH_TOKEN": "stale", "GITHUB_TOKEN": "stale"})
    conversation = SimpleNamespace(state=SimpleNamespace(secret_registry=registry))
    executor = TerminalExecutor(working_dir=str(home), terminal_type="subprocess")
    try:
        for expected in ("token-A", "token-B"):
            write_token_file(token_file, expected)
            observation = executor(
                TerminalAction(command='export GH_TOKEN=stale GITHUB_TOKEN=stale; gh pr list', timeout=10),
                conversation,
            )
            assert observation.exit_code == 0
            # Interactive Bash may include bracketed-paste mode toggles.
            output = observation.text.replace("\x1b[?2004l", "").replace("\x1b[?2004h", "")
            assert output.strip().splitlines() == [expected, expected, "pr", "list"]
    finally:
        executor.close()


@pytest.mark.integration
def test_runner_git_remote_and_helper_survive_rotation(
    runner_git_commands, tmp_path, monkeypatch
):
    token_file = tmp_path / "auth" / "gh_token"
    monkeypatch.setattr(base_runner, "CONTAINER_GH_TOKEN_FILE", str(token_file))
    commands = runner_git_commands("coadvisor", rotating=True)
    home = tmp_path / "home"
    home.mkdir()
    env = {
        "PATH": os.environ["PATH"], "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "GIT_CONFIG_GLOBAL": str(home / ".gitconfig"), "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0", "GH_TOKEN": BOT, "GITHUB_TOKEN": BOT,
    }

    def git(*args, input=None):
        return subprocess.run(
            ["git", *args], input=input, env=env, text=True, capture_output=True,
            check=True, timeout=10,
        ).stdout.strip()

    source = tmp_path / "source.git"
    git("init", "--bare", str(source))
    git("config", "--global", f"url.{source.as_uri()}.insteadOf", "https://github.com/test/project.git")
    for command in commands[:-1]:
        subprocess.run(
            ["bash", "-c", command], env=env, text=True, capture_output=True,
            check=True, timeout=10,
        )
    clone = shlex.split(commands[-1])
    assert clone.pop() == "2>&1"
    checkout = tmp_path / "checkout"
    clone[-1] = str(checkout)
    subprocess.run(clone, env=env, text=True, capture_output=True, check=True, timeout=10)

    assert git("-C", str(checkout), "config", "--get-regexp", r"remote\..*url") == (
        "remote.origin.url https://github.com/test/project.git"
    )
    assert git("-C", str(checkout), "remote", "get-url", "--push", "origin") == source.as_uri()
    for expected in (BOT, "ghs_replacement_token"):
        write_token_file(token_file, expected)
        credentials = git("credential", "fill", input="protocol=https\nhost=github.com\n\n")
        assert "username=x-access-token" in credentials.splitlines()
        assert f"password={expected}" in credentials.splitlines()
    config = git("-C", str(checkout), "config", "--list")
    assert BOT not in config
    assert "ghs_replacement_token" not in config
    assert not (home / ".git-credentials").exists()
    assert not (home / ".config" / "git" / "credentials").exists()


def test_suppressed_path_makes_the_pat_win(tmp_path, monkeypatch):
    """End to end through load_github_token(), against a fresh rotating file."""
    token_file = tmp_path / "gh_token"
    token_file.write_text(BOT)
    monkeypatch.setenv("GITHUB_TOKEN", PAT)
    monkeypatch.setenv("GH_TOKEN", PAT)

    # Without suppression the rotating file wins — the flip-flop's other half.
    monkeypatch.setenv(gh_mod.GH_TOKEN_FILE_ENV, str(token_file))
    assert gh_mod.load_github_token() == BOT

    auth = resolve_github_auth(ADVISOR, BOT, PAT, token_file.parent)
    monkeypatch.setenv(gh_mod.GH_TOKEN_FILE_ENV, auth.token_file)
    assert gh_mod.load_github_token() == PAT


def test_advisor_identity_lookup_ignores_bot_login_override(monkeypatch):
    class Response:
        status_code = 200

        @staticmethod
        def json():
            return {"login": "Thes-Human"}

    class Client:
        @staticmethod
        def get_raw(path):
            assert path == "/user"
            return Response()

    monkeypatch.setenv("SCIENCEHANDS_APP_SLUG", "sciencehands-app")

    assert app_mod.get_self_login(Client(), honor_env_identity=False) == "Thes-Human"


@pytest.mark.parametrize("filename", ADVISOR_CONFIGS)
def test_advisor_mcp_command_carries_the_token_file(filename, monkeypatch):
    """MCP subprocesses get a scrubbed env; only an explicit export reaches them."""
    config = load_yaml(CONFIG_DIR / filename)

    def command(built: dict) -> str:
        return built["mcpServers"][ADVISOR]["args"][1]

    monkeypatch.setenv(gh_mod.GH_TOKEN_FILE_ENV, NO_ROTATING_TOKEN_FILE)
    suppressed = command(build_mcp_config_agent(config, "default"))
    monkeypatch.delenv(gh_mod.GH_TOKEN_FILE_ENV)
    default = command(build_mcp_config_agent(config, "default"))

    assert f"export SCIENCEHANDS_GH_TOKEN_FILE='{NO_ROTATING_TOKEN_FILE}'" in suppressed
    assert (
        f"export SCIENCEHANDS_GH_TOKEN_FILE='{gh_mod.DEFAULT_GH_TOKEN_FILE}'" in default
    ), "the bot-token fallback must keep rotation"
