import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from sciencehands import settings


INSTALLER = Path(__file__).resolve().parents[1] / "install.sh"


@pytest.fixture
def installer(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / ".git").mkdir()
    (checkout / "sciencehands").mkdir()
    (checkout / "sciencehands/settings.py").touch()
    (checkout / "uv.lock").touch()
    shutil.copy(INSTALLER, checkout / "install.sh")
    venv_bin = checkout / ".venv/bin"
    venv_bin.mkdir(parents=True)
    commands = tmp_path / "bin"
    commands.mkdir()

    def executable(path, text):
        path.write_text(text)
        path.chmod(0o755)

    for command in ("git", "gh", "docker", "tmux", "uv"):
        executable(
            commands / command,
            "#!/bin/bash\n"
            'printf "%s %s\\n" "${0##*/}" "$*" >> "$TEST_COMMAND_LOG"\n'
            'if [[ "${1:-} ${2:-}" == "repo clone" ]]; then cp -R "$TEST_CHECKOUT" sh; '
            'elif [[ "${1:-}" == api && "$*" == *"repos/"* ]]; then echo 123; '
            'elif [[ "${1:-}" == api ]]; then echo testuser; '
            'elif [[ "${1:-} ${2:-}" == "repo view" ]]; then '
            "printf 'true\\tADMIN\\n'; fi\n",
        )
    executable(venv_bin / "python", '#!/bin/bash\nexec "$TEST_PYTHON" "$@"\n')
    executable(
        venv_bin / "sciencehands",
        "#!/bin/bash\n"
        'printf "%s\\n" "$*" >> "$TEST_LOG"\n'
        'if [[ $1 == config ]]; then\n'
        '  exec "$TEST_PYTHON" -c "from sciencehands.cli import main; main()" "$@"\n'
        "fi\n"
        'if [[ $1 == github-app && $2 == join ]]; then\n'
        '  exec "$TEST_PYTHON" -c \'import sys; from pathlib import Path; '
        'from sciencehands import settings; '
        'shared = settings.read_env_file(Path(sys.argv[1])); '
        'updates = {"SCIENCEHANDS_GH_APP_CLIENT_ID": "joined", '
        '"SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH": "/joined.pem", "SCIENCEHANDS_APP_SLUG": "joined", '
        '"SCIENCEHANDS_GH_APP_INSTALLATION_ID": None}; '
        'updates.update({k: shared[k] for k in ("SCIENCEHANDS_TEAM_RUNS_ON", '
        '"SCIENCEHANDS_TEAM_RENDER_APP_ID") if shared.get(k)}); '
        'settings.update_env_file(settings.user_env_file(), updates)\' "$3"\n'
        "fi\n"
        'if [[ $1 == github-app && $2 == create ]]; then\n'
        '  if [[ " $* " == *" --renderer "* ]]; then\n'
        '    exec "$TEST_PYTHON" -c \'from sciencehands import settings; '
        'settings.update_env_file(settings.user_env_file(), {"SCIENCEHANDS_TEAM_RENDER_APP_ID": "222"})\'\n'
        "  fi\n"
        '  exec "$TEST_PYTHON" -c \'from sciencehands import settings; '
        'settings.update_env_file(settings.user_env_file(), '
        '{"SCIENCEHANDS_GH_APP_CLIENT_ID": "created", "SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH": "/created.pem", '
        '"SCIENCEHANDS_APP_SLUG": "created", "SCIENCEHANDS_GH_APP_INSTALLATION_ID": None})\'\n'
        "fi\n"
        'if [[ $1 == init ]]; then\n'
        '  [[ $VIRTUAL_ENV == "$PWD/.venv" && ${PATH%%:*} == "$VIRTUAL_ENV/bin" ]] || exit 1\n'
        '  exec "$TEST_PYTHON" -c \'import json, os; from sciencehands import settings; '
        'values = {k: v.value for k, v in settings.resolve().values.items()}; '
        'assert values["SCIENCEHANDS_TEAM_RENDER_APP_ID"]; '
        'open(os.environ["TEST_EFFECTIVE"], "w").write(json.dumps(values))\'\n'
        "fi\n",
    )
    env = {key: value for key, value in os.environ.items() if not key.startswith("SCIENCEHANDS_")}
    env.update(
        HOME=str(tmp_path),
        XDG_CONFIG_HOME=str(tmp_path / "config"),
        PATH=f"{commands}:/usr/bin:/bin",
        PYTHONPATH=str(INSTALLER.parent),
        TEST_PYTHON=sys.executable,
        TEST_LOG=str(tmp_path / "commands.log"),
        TEST_COMMAND_LOG=str(tmp_path / "external-commands.log"),
        TEST_CHECKOUT=str(checkout),
        TEST_EFFECTIVE=str(tmp_path / "effective.json"),
        VIRTUAL_ENV="/unrelated/project/.venv",
    )
    return checkout, env


def run_installer(installer, renderer_input):
    checkout, env = installer
    return subprocess.run(
        ["bash", str(checkout / "install.sh"), "--repo", "owner/repo"],
        input="\n\nexisting\ny\nn\n" + renderer_input,
        text=True,
        capture_output=True,
        cwd=checkout,
        env=env,
    )


def test_standalone_clones_main(installer, tmp_path):
    _, env = installer
    env["SCIENCEHANDS_TEAM_RENDER_APP_ID"] = "111"
    standalone = tmp_path / "standalone.sh"
    shutil.copy(INSTALLER, standalone)

    result = subprocess.run(
        ["bash", str(standalone), "--repo", "owner/repo"],
        input="\n\nexisting\ny\nn\n\nn\n",
        text=True,
        capture_output=True,
        cwd=tmp_path,
        env=env,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert (
        "gh repo clone https://github.com/NLR-Theseus/sciencehands.git ./sh -- --branch main"
        in Path(env["TEST_COMMAND_LOG"]).read_text()
    )
    assert "init --repo owner/repo" in Path(env["TEST_LOG"]).read_text()


def test_branch_option_is_rejected(installer):
    checkout, env = installer
    result = subprocess.run(
        ["bash", str(checkout / "install.sh"), "--repo", "owner/repo", "--branch", "feature"],
        text=True,
        capture_output=True,
        cwd=checkout,
        env=env,
    )

    assert result.returncode != 0
    assert "Unknown argument: --branch" in result.stderr
    assert not Path(env["TEST_COMMAND_LOG"]).exists()


def test_reusing_renderer_saves_missing_app_id(installer):
    result = run_installer(installer, "12345\n\nn\n")

    assert result.returncode == 0, result.stdout + result.stderr
    _, env = installer
    saved = settings.read_env_file(Path(env["XDG_CONFIG_HOME"]) / "sciencehands/.env")
    assert saved["SCIENCEHANDS_TEAM_RENDER_APP_ID"] == "12345"


@pytest.mark.parametrize("source", ["environment", "settings"])
def test_reusing_renderer_preserves_configured_app_id(installer, source):
    _, env = installer
    if source == "environment":
        env["SCIENCEHANDS_TEAM_RENDER_APP_ID"] = "67890"
    else:
        settings_file = Path(env["XDG_CONFIG_HOME"]) / "sciencehands/.env"
        settings_file.parent.mkdir(parents=True)
        settings_file.write_text("SCIENCEHANDS_TEAM_RENDER_APP_ID=67890\n")

    result = run_installer(installer, "\nn\n")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Existing renderer App ID" not in result.stderr
    assert "config set SCIENCEHANDS_TEAM_RENDER_APP_ID" not in Path(env["TEST_LOG"]).read_text()


def test_reusing_renderer_preserves_joined_app_id(installer, tmp_path):
    checkout, env = installer
    env.update(
        SCIENCEHANDS_GH_APP_CLIENT_ID="old",
        SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH="/old.pem",
        SCIENCEHANDS_APP_SLUG="old",
        SCIENCEHANDS_GH_APP_INSTALLATION_ID="123",
        SCIENCEHANDS_TEAM_RENDER_APP_ID="111",
        SCIENCEHANDS_TEAM_RUNS_ON="old-runner",
    )
    shared = tmp_path / "shared.env"
    shared.write_text(
        "SCIENCEHANDS_GITHUB_HOST=github.com\n"
        "SCIENCEHANDS_TEAM_RENDER_APP_ID=67890\n"
        "SCIENCEHANDS_TEAM_RUNS_ON=new-runner\n"
    )
    result = subprocess.run(
        ["bash", str(checkout / "install.sh"), "--repo", "owner/repo"],
        input=f"\n\njoin\n{shared}\n/key.pem\nn\n\nn\n",
        text=True,
        capture_output=True,
        cwd=checkout,
        env=env,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Existing renderer App ID" not in result.stderr
    assert "config set SCIENCEHANDS_TEAM_RENDER_APP_ID" not in Path(env["TEST_LOG"]).read_text()
    effective = json.loads(Path(env["TEST_EFFECTIVE"]).read_text())
    assert effective["SCIENCEHANDS_GH_APP_CLIENT_ID"] == "joined"
    assert effective["SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH"] == "/joined.pem"
    assert effective["SCIENCEHANDS_APP_SLUG"] == "joined"
    assert "SCIENCEHANDS_GH_APP_INSTALLATION_ID" not in effective
    assert effective["SCIENCEHANDS_TEAM_RENDER_APP_ID"] == "67890"
    assert effective["SCIENCEHANDS_TEAM_RUNS_ON"] == "new-runner"


def test_join_preserves_settings_omitted_from_shared_file(installer, tmp_path):
    checkout, env = installer
    env["SCIENCEHANDS_TEAM_RENDER_APP_ID"] = "111"
    env["SCIENCEHANDS_TEAM_RUNS_ON"] = "old-runner"
    shared = tmp_path / "shared.env"
    shared.write_text("SCIENCEHANDS_GITHUB_HOST=github.com\n")

    result = subprocess.run(
        ["bash", str(checkout / "install.sh"), "--repo", "owner/repo"],
        input=f"\n\njoin\n{shared}\n/key.pem\nn\n\nn\n",
        text=True,
        capture_output=True,
        cwd=checkout,
        env=env,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    effective = json.loads(Path(env["TEST_EFFECTIVE"]).read_text())
    assert effective["SCIENCEHANDS_TEAM_RENDER_APP_ID"] == "111"
    assert effective["SCIENCEHANDS_TEAM_RUNS_ON"] == "old-runner"


def test_new_agent_app_uses_created_settings(installer):
    checkout, env = installer
    env.update(
        SCIENCEHANDS_GH_APP_CLIENT_ID="old",
        SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH="/old.pem",
        SCIENCEHANDS_APP_SLUG="old",
        SCIENCEHANDS_GH_APP_INSTALLATION_ID="123",
        SCIENCEHANDS_TEAM_RENDER_APP_ID="111",
        SCIENCEHANDS_TEAM_RUNS_ON="old-runner",
    )

    result = subprocess.run(
        ["bash", str(checkout / "install.sh"), "--repo", "owner/repo"],
        input="\n\ncreate\ny\nn\n\nn\n",
        text=True,
        capture_output=True,
        cwd=checkout,
        env=env,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    effective = json.loads(Path(env["TEST_EFFECTIVE"]).read_text())
    assert effective["SCIENCEHANDS_GH_APP_CLIENT_ID"] == "created"
    assert effective["SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH"] == "/created.pem"
    assert effective["SCIENCEHANDS_APP_SLUG"] == "created"
    assert "SCIENCEHANDS_GH_APP_INSTALLATION_ID" not in effective
    assert effective["SCIENCEHANDS_TEAM_RENDER_APP_ID"] == "111"
    assert effective["SCIENCEHANDS_TEAM_RUNS_ON"] == "old-runner"


def test_new_renderer_uses_created_id(installer):
    checkout, env = installer
    env["SCIENCEHANDS_TEAM_RENDER_APP_ID"] = "111"
    env["SCIENCEHANDS_GH_APP_CLIENT_ID"] = "existing"

    result = subprocess.run(
        ["bash", str(checkout / "install.sh"), "--repo", "owner/repo"],
        input="\n\nexisting\ny\ny\nn\n",
        text=True,
        capture_output=True,
        cwd=checkout,
        env=env,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    effective = json.loads(Path(env["TEST_EFFECTIVE"]).read_text())
    assert effective["SCIENCEHANDS_TEAM_RENDER_APP_ID"] == "222"
    assert effective["SCIENCEHANDS_GH_APP_CLIENT_ID"] == "existing"


@pytest.mark.parametrize("continue_setup", [True, False])
def test_declining_renderer_access_requires_confirmation(installer, continue_setup):
    _, env = installer
    env["SCIENCEHANDS_TEAM_RENDER_APP_ID"] = "111"
    confirmation = "y" if continue_setup else "n"

    result = run_installer(installer, f"456\nn\n{confirmation}\nn\n")

    assert "renderer may be unable to update team files" in result.stderr
    assert "Continue without granting renderer access?" in result.stderr
    assert (result.returncode == 0) == continue_setup
    assert ("init --repo owner/repo" in Path(env["TEST_LOG"]).read_text()) == continue_setup


@pytest.mark.parametrize("invalid", ["", "0", "not-an-id"])
def test_reusing_renderer_rejects_invalid_app_id(installer, invalid):
    result = run_installer(installer, invalid + "\n")

    assert result.returncode != 0
    assert "Expected a numeric renderer App ID" in result.stderr
    assert "init --repo" not in Path(installer[1]["TEST_LOG"]).read_text()
