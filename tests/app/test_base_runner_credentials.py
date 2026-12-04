from __future__ import annotations

from pathlib import Path
import os
import subprocess

import pytest

from sciencehands import paths, settings
from sciencehands.app import base_runner


@pytest.fixture
def credential_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "deployment"
    home.mkdir()
    monkeypatch.setattr(paths, "sciencehands_home", lambda: home)
    settings.secrets_env_file().write_text("export TEST_KEY=example\n")
    directory = tmp_path / "mounts"
    directory.mkdir()
    return directory


def test_credentials_without_corporate_ca(credential_dir: Path):
    sfapi = paths.sciencehands_home() / ".superfacility"
    sfapi.mkdir()
    volumes = base_runner._agent_credential_volumes(credential_dir)

    copied = credential_dir / "secrets.env"
    assert volumes == [f"{copied}:/run/secrets/secrets.env:ro"]
    assert copied.read_text() == settings.secrets_env_file().read_text()
    assert copied.stat().st_mode & 0o777 == 0o644
    # HPC credentials are copied into the container, never bind-mounted.
    assert (sfapi, str(sfapi)) in base_runner._agent_credential_copies()


def test_invalid_numeric_secrets_rejected_before_copy(credential_dir: Path):
    settings.secrets_env_file().write_text("MCP_TOOL_TIMEOUT_SECONDS=0\n")
    with pytest.raises(ValueError, match="MCP_TOOL_TIMEOUT_SECONDS"):
        base_runner._agent_credential_volumes(credential_dir)
    assert not (credential_dir / "secrets.env").exists()


@pytest.mark.parametrize("symlink", [False, True])
def test_corporate_ca_from_secrets_is_mounted_read_only(
    credential_dir: Path, monkeypatch: pytest.MonkeyPatch, symlink: bool,
):
    certificate = credential_dir / "corporate ca.pem"
    certificate.write_text("test CA\n")
    configured = credential_dir / "ca-link.pem" if symlink else certificate
    if symlink:
        configured.symlink_to(certificate)
    settings.secrets_env_file().write_text(
        f'export CORPORATE_SSL_PATH="{configured}"\n'
    )
    monkeypatch.delenv("CORPORATE_SSL_PATH", raising=False)

    volumes = base_runner._agent_credential_volumes(credential_dir)

    assert f"{certificate.resolve()}:{configured}:ro" in volumes


def test_configured_sfapi_key_path_is_copied(credential_dir: Path):
    key_dir = credential_dir / "home" / ".superfacility"
    key_dir.mkdir(parents=True)
    settings.secrets_env_file().write_text(f'export SFAPI_KEY_PATH="{key_dir}"\n')

    assert (key_dir.resolve(), str(key_dir)) in base_runner._agent_credential_copies()
    assert not any(str(key_dir) in v for v in base_runner._agent_credential_volumes(credential_dir))


def test_sfapi_key_path_under_deployment_mount_is_not_duplicated(credential_dir: Path):
    sfapi = paths.sciencehands_home() / ".superfacility"
    sfapi.mkdir()
    settings.secrets_env_file().write_text(f'export SFAPI_KEY_PATH="{sfapi}"\n')

    copies = base_runner._agent_credential_copies()

    assert [c for c in copies if str(sfapi) in c[1]] == [(sfapi, str(sfapi))]


def test_home_relative_sfapi_key_path_is_copied_to_container_home(
    credential_dir: Path, monkeypatch: pytest.MonkeyPatch,
):
    home = credential_dir / "home"
    key_dir = home / ".superfacility"
    key_dir.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    settings.secrets_env_file().write_text('export SFAPI_KEY_PATH="~/.superfacility"\n')

    expected = (key_dir.resolve(), f"{base_runner.CONTAINER_HOME}/.superfacility")
    assert expected in base_runner._agent_credential_copies()


def test_template_sfapi_path_expands_consistently_in_host_and_container(
    credential_dir: Path, monkeypatch: pytest.MonkeyPatch,
):
    template = Path(__file__).resolve().parents[2] / "template.secrets.env_"
    line = next(line for line in template.read_text().splitlines() if line.startswith("# export SFAPI_KEY_PATH="))
    home = credential_dir / "home"
    key_dir = home / ".superfacility"
    key_dir.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    settings.secrets_env_file().write_text(line.removeprefix("# ") + "\n")
    copies = base_runner._agent_credential_copies()

    container_home = base_runner.CONTAINER_HOME
    result = subprocess.run(
        ["bash", "-c", 'source "$1"; printf "%s" "$SFAPI_KEY_PATH"', "bash", str(settings.secrets_env_file())],
        check=True, capture_output=True, text=True, env={**os.environ, "HOME": container_home},
    )
    assert result.stdout == f"{container_home}/.superfacility"
    assert (key_dir.resolve(), result.stdout) in copies


@pytest.mark.parametrize("value", ["missing", "relative/key"])
def test_unusable_sfapi_key_path_is_not_copied(credential_dir: Path, value: str):
    configured = str(credential_dir / value) if value == "missing" else value
    settings.secrets_env_file().write_text(f'export SFAPI_KEY_PATH="{configured}"\n')

    assert not any(configured in d for _, d in base_runner._agent_credential_copies())


@pytest.mark.parametrize("value", ["missing.pem", "directory", "relative"])
def test_invalid_corporate_ca_fails_before_container_launch(
    credential_dir: Path, value: str,
):
    certificate = credential_dir / value
    if value == "directory":
        certificate.mkdir()
    configured = value if value == "relative" else str(certificate)
    settings.secrets_env_file().write_text(
        f'export CORPORATE_SSL_PATH="{configured}"\n'
    )

    error = ValueError if value == "relative" else FileNotFoundError
    with pytest.raises(error, match="CORPORATE_SSL_PATH"):
        base_runner._agent_credential_volumes(credential_dir)


def _renew(path: Path, text: str) -> None:
    """Rewrite a file and move its mtime, as a renewed key would."""
    path.write_text(text)
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))


def test_credentials_are_copied_again_only_when_the_host_files_change(tmp_path: Path, capsys):
    key_dir = tmp_path / "ssh"
    key_dir.mkdir()
    key = key_dir / "key"
    key.write_text("first")
    copies = [(key_dir, "/work/ssh")]
    copied = []

    def copy(container_id, items):
        copied.append((container_id, [(src, dst) for src, dst in items]))

    stamp = base_runner._refresh_agent_credentials("cid", copies, None, "agent", copy=copy)
    assert len(copied) == 1
    assert "changed on the host" not in capsys.readouterr().out

    # A trigger with nothing changed copies nothing.
    assert base_runner._refresh_agent_credentials("cid", copies, stamp, "agent", copy=copy) == stamp
    assert len(copied) == 1

    # A renewed key and a new file in the directory are both noticed.
    _renew(key, "renewed")
    stamp = base_runner._refresh_agent_credentials("cid", copies, stamp, "agent", copy=copy)
    assert len(copied) == 2
    assert "changed on the host; copied them again" in capsys.readouterr().out
    (key_dir / "key-cert.pub").write_text("cert")
    base_runner._refresh_agent_credentials("cid", copies, stamp, "agent", copy=copy)
    assert len(copied) == 3


def test_a_failed_credential_copy_warns_and_is_retried(tmp_path: Path, capsys):
    key = tmp_path / "key"
    key.write_text("k")
    copies = [(key, "/work/ssh/key")]
    attempts = []

    def failing(container_id, items):
        attempts.append(container_id)
        raise RuntimeError("copy denied")

    stamp = base_runner._refresh_agent_credentials("cid", copies, None, "agent", copy=failing)
    assert stamp is None
    assert "HPC credentials unavailable in the container: copy denied" in capsys.readouterr().err
    base_runner._refresh_agent_credentials("cid", copies, stamp, "agent", copy=failing)
    assert len(attempts) == 2


def test_no_credentials_means_no_copy():
    def copy(*args):
        raise AssertionError("nothing to copy")

    assert base_runner._refresh_agent_credentials(None, [], None, "agent", copy=copy) is None
