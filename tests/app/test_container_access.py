"""Host↔container access: conversation-store ACLs and credential copies.

Hermetic except where marked ``docker``: the live tests prove the two things unit
tests cannot — that uid 10001 can write an ACL-granted directory the host user can
then clean up, and that a copied ``0600`` key arrives owned by the agent, ``0600``.
"""

from __future__ import annotations

import io
import os
import platform
import shutil
import subprocess
import tarfile
import uuid
from pathlib import Path

import pytest

from sciencehands.app import container_access as ca


@pytest.mark.parametrize(("system", "has_setfacl", "info", "reason"), [
    ("Darwin", True, None, ca.NOT_NATIVE_LINUX),
    ("Linux", False, '["name=seccomp"]|Ubuntu', "setfacl"),
    ("Linux", True, None, "could not query Docker"),
    ("Linux", True, '["name=seccomp"]|Docker Desktop', ca.DOCKER_DESKTOP),
    ("Linux", True, '["name=seccomp","name=rootless"]|Ubuntu', "remapped"),
    ("Linux", True, '["name=userns"]|Ubuntu', "remapped"),
    ("Linux", True, '["name=seccomp","name=cgroupns"]|Ubuntu', None),
])
def test_acl_used_only_for_native_linux_without_uid_remapping(system, has_setfacl, info, reason):
    blocker = ca.acl_blocker(system=system, has_setfacl=has_setfacl, docker_info=info)
    if reason is None:
        assert blocker is None
    else:
        assert reason in blocker


@pytest.mark.parametrize(("blocker", "warns"), [
    (ca.NOT_NATIVE_LINUX, False),
    (ca.DOCKER_DESKTOP, False),
    ("container uids are remapped (rootless or userns-remap Docker)", True),
    ("setfacl is not installed (package: acl)", True),
])
def test_fallback_is_0777_and_warns_only_where_it_weakens_native_linux(
    tmp_path, capsys, blocker, warns,
):
    ca.grant_agent_dir_access(tmp_path, blocker=lambda: blocker)
    assert tmp_path.stat().st_mode & 0o777 == 0o777
    assert ("falling back to mode 0777" in capsys.readouterr().err) == warns


def test_failed_setfacl_falls_back_with_reason(tmp_path, capsys):
    def fail(args, **kwargs):
        raise subprocess.CalledProcessError(1, args, stderr="Operation not supported")

    ca.grant_agent_dir_access(tmp_path, blocker=lambda: None, run=fail)
    assert tmp_path.stat().st_mode & 0o777 == 0o777
    assert "Operation not supported" in capsys.readouterr().err


@pytest.mark.parametrize("host_uid", [1000, ca.AGENT_UID])
def test_acl_names_each_user_once(tmp_path, monkeypatch, host_uid):
    # setfacl rejects a duplicate entry, so a host user with the agent's uid
    # must get one named entry, not a failed grant and a 0777 fallback.
    monkeypatch.setattr(ca.os, "getuid", lambda: host_uid)
    calls = []
    ca.grant_agent_dir_access(
        tmp_path, blocker=lambda: None, run=lambda args, **kw: calls.append(args),
    )
    spec = calls[0][2].split(",")
    access = [e for e in spec if not e.startswith("d:")]
    named = [e for e in access if e.startswith("u:") and e != "u::rwx"]
    assert sorted(named) == sorted({f"u:{ca.AGENT_UID}:rwx", f"u:{host_uid}:rwx"})
    assert len(named) == len(set(named))


@pytest.mark.skipif(
    platform.system() != "Linux" or shutil.which("setfacl") is None,
    reason="needs Linux setfacl",
)
def test_acl_excludes_other_users_and_is_inherited(tmp_path, capsys):
    store = tmp_path / "store"
    store.mkdir()
    ca.grant_agent_dir_access(store, blocker=lambda: None)
    if "falling back" in capsys.readouterr().err:
        pytest.skip("filesystem does not support ACLs")
    acl = subprocess.run(["getfacl", "-pn", str(store)], capture_output=True, text=True).stdout
    assert f"user:{ca.AGENT_UID}:rwx" in acl
    assert f"default:user:{ca.AGENT_UID}:rwx" in acl
    assert "other::---" in acl and "default:other::---" in acl
    child = store / "child"
    child.mkdir()
    inherited = subprocess.run(["getfacl", "-pn", str(child)], capture_output=True, text=True).stdout
    assert f"user:{ca.AGENT_UID}:rwx" in inherited
    assert f"user:{os.getuid()}:rwx" in inherited


def test_tar_preserves_modes_and_sets_agent_owner(tmp_path):
    key_dir = tmp_path / ".superfacility"
    key_dir.mkdir(mode=0o700)
    (key_dir / "priv_key.pem").write_text("key")
    (key_dir / "priv_key.pem").chmod(0o600)
    (key_dir / "clientid.txt").write_text("id")
    (key_dir / "clientid.txt").chmod(0o644)
    data = ca._tar_for([(key_dir, "/home/openhands/.superfacility")])
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        members = {m.name: m for m in tar.getmembers()}
    assert set(members) == {
        "home/openhands/.superfacility",
        "home/openhands/.superfacility/priv_key.pem",
        "home/openhands/.superfacility/clientid.txt",
    }
    assert all((m.uid, m.gid) == (ca.AGENT_UID, ca.AGENT_GID) for m in members.values())
    assert members["home/openhands/.superfacility/priv_key.pem"].mode & 0o777 == 0o600
    assert members["home/openhands/.superfacility/clientid.txt"].mode & 0o777 == 0o644


def test_copy_streams_over_stdin_and_reports_failure(tmp_path):
    key = tmp_path / "key.pem"
    key.write_text("secret-material")
    calls = []

    def run(args, **kwargs):
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 1, stdout=b"", stderr=b"boom")

    with pytest.raises(RuntimeError, match="boom"):
        ca.copy_into_container("cid", [(key, "/home/openhands/key.pem")], run=run)
    args, kwargs = calls[0]
    assert args[:6] == ["docker", "exec", "-i", "-u", "0", "cid"]
    assert all("secret-material" not in a for a in args)
    assert b"secret-material" in kwargs["input"]


def test_copy_without_container_id_fails_only_when_there_is_something_to_copy(tmp_path):
    ca.copy_into_container(None, [])
    with pytest.raises(RuntimeError, match="id is unknown"):
        ca.copy_into_container(None, [(tmp_path, "/x")])


_IMAGE = os.getenv("SCIENCEHANDS_AGENT_SERVER_IMAGE")


@pytest.mark.docker
@pytest.mark.integration
@pytest.mark.skipif(not _IMAGE, reason="SCIENCEHANDS_AGENT_SERVER_IMAGE is required")
def test_live_container_access(tmp_path):
    """uid 10001 writes the granted store, host cleans it up; keys arrive 0600 and agent-owned."""
    store = tmp_path / "store"
    store.mkdir()
    ca.grant_agent_dir_access(store)
    key_dir = tmp_path / ".superfacility"
    key_dir.mkdir(mode=0o700)
    (key_dir / "priv_key.pem").write_text("dummy")
    (key_dir / "priv_key.pem").chmod(0o600)

    name = f"sh-container-access-{uuid.uuid4().hex}"
    subprocess.run(
        ["docker", "run", "-d", "--rm", "--name", name, "--user", "10001:10001",
         "-v", f"{store}:/store", "--entrypoint", "sleep", _IMAGE, "120"],
        check=True, capture_output=True, timeout=60,
    )
    try:
        subprocess.run(
            ["docker", "exec", name, "sh", "-c",
             "mkdir -p /store/conv/events && echo x > /store/conv/events/e.json"],
            check=True, capture_output=True, timeout=30,
        )
        ca.copy_into_container(name, [(key_dir, "/home/openhands/.superfacility")])
        stat = subprocess.run(
            ["docker", "exec", name, "stat", "-c", "%a %u",
             "/home/openhands/.superfacility/priv_key.pem"],
            check=True, capture_output=True, text=True, timeout=30,
        ).stdout.split()
        assert stat == ["600", str(ca.AGENT_UID)]
        readable = subprocess.run(
            ["docker", "exec", name, "cat", "/home/openhands/.superfacility/priv_key.pem"],
            capture_output=True, text=True, timeout=30,
        )
        assert readable.stdout == "dummy"
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=30)

    shutil.rmtree(store / "conv")
    assert not (store / "conv").exists()
