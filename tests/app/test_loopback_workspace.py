"""Agent containers publish their API port on 127.0.0.1 only."""

from __future__ import annotations

import subprocess
import threading
from typing import Any, List

import pytest

from openhands.workspace.docker import workspace as sdk_workspace
from sciencehands.app import loopback_workspace as lw


def test_bare_publish_specs_are_bound_to_loopback():
    argv = [
        "docker", "run", "-d", "-e", "A=1",
        "-p", "38917:8000", "-p", "38918:8001", "--publish=38919:8002",
        "image", "--host", "0.0.0.0", "--port", "8000",
    ]
    assert lw.loopback_publish_args(argv) == [
        "docker", "run", "-d", "-e", "A=1",
        "-p", "127.0.0.1:38917:8000", "-p", "127.0.0.1:38918:8001",
        "--publish=127.0.0.1:38919:8002",
        "image", "--host", "0.0.0.0", "--port", "8000",
    ]


def test_specs_with_an_address_and_other_commands_are_untouched():
    argv = ["docker", "run", "-p", "127.0.0.1:1:8000", "-p", "0.0.0.0:2:8000", "image"]
    assert lw.loopback_publish_args(argv) == argv
    assert lw.loopback_publish_args(["docker", "stop", "-p", "1:2"]) == ["docker", "stop", "-p", "1:2"]


@pytest.mark.parametrize("addresses", [
    ["0.0.0.0:38917"],
    ["127.0.0.1:38917", "[::]:38917"],
    [],
])
def test_any_address_besides_loopback_is_refused(addresses):
    with pytest.raises(RuntimeError, match="Refusing to run the agent"):
        lw.check_loopback_only(addresses)


def test_loopback_only_passes():
    lw.check_loopback_only(["127.0.0.1:38917"])


class _Completed:
    def __init__(self, stdout: str = "", returncode: int = 0) -> None:
        self.stdout = stdout
        self.stderr = ""
        self.returncode = returncode


def _fake_start(record: List[Any]):
    """Stands in for the SDK's _start_container: runs docker through its module's execute_command."""

    def start(self, image: str, context: Any) -> None:
        sdk_workspace.execute_command(["docker", "run", "-d", "-p", "38917:8000", image])
        self._container_id = "cid"

    return start


def _workspace(monkeypatch, published: str):
    ran: List[Any] = []
    cleaned: List[str] = []
    ports = {"stdout": "127.0.0.1:38917\n"}
    monkeypatch.setattr(sdk_workspace, "execute_command", lambda cmd, *a, **k: ran.append(cmd) or _Completed())
    monkeypatch.setattr(sdk_workspace.DockerWorkspace, "_start_container", _fake_start(ran))
    monkeypatch.setattr(
        lw.subprocess, "run",
        lambda argv, **kw: (ran.append(argv), _Completed(ports["stdout"]))[1],
    )
    # model_construct runs model_post_init, which starts a container once already.
    ws = lw.LoopbackDockerWorkspace.model_construct(server_image="img")
    object.__setattr__(ws, "cleanup", lambda: cleaned.append("cleanup"))
    ran.clear()
    ports["stdout"] = published
    return ws, ran, cleaned


def test_start_publishes_on_loopback_and_restores_the_sdk(monkeypatch):
    ws, ran, cleaned = _workspace(monkeypatch, "127.0.0.1:38917\n")
    before = sdk_workspace.execute_command
    ws._start_container("img", None)
    assert ran[0] == ["docker", "run", "-d", "-p", "127.0.0.1:38917:8000", "img"]
    assert ran[1] == ["docker", "port", "cid", "8000/tcp"]
    assert sdk_workspace.execute_command is before
    assert cleaned == []


def test_start_stops_the_container_when_the_port_is_exposed(monkeypatch):
    ws, _ran, cleaned = _workspace(monkeypatch, "0.0.0.0:38917\n[::]:38917\n")
    with pytest.raises(RuntimeError, match="0.0.0.0:38917"):
        ws._start_container("img", None)
    assert cleaned == ["cleanup"]


def test_unreadable_ports_count_as_exposed(monkeypatch):
    monkeypatch.setattr(
        lw.subprocess, "run",
        lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "no such container"),
    )
    with pytest.raises(RuntimeError, match="no such container"):
        lw.published_addresses("cid")


def test_overlapping_starts_leave_the_sdk_unpatched(monkeypatch):
    """A start waiting on the lock must not take the other start's wrapper for the original."""
    ws, ran, _cleaned = _workspace(monkeypatch, "127.0.0.1:38917\n")
    sdk_function = sdk_workspace.execute_command
    first_inside = threading.Event()
    release_first = threading.Event()
    calls = {"n": 0}

    def start(self, image: str, context: Any) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            first_inside.set()
            assert release_first.wait(5)
        sdk_workspace.execute_command(["docker", "run", "-p", "1:8000", image])
        self._container_id = "cid"

    monkeypatch.setattr(sdk_workspace.DockerWorkspace, "_start_container", start)
    first = threading.Thread(target=ws._start_container, args=("a", None))
    first.start()
    assert first_inside.wait(5)
    second = threading.Thread(target=ws._start_container, args=("b", None))
    second.start()
    release_first.set()
    first.join(5)
    second.join(5)

    assert sdk_workspace.execute_command is sdk_function
    runs = [cmd for cmd in ran if cmd[:2] == ["docker", "run"]]
    assert runs == [
        ["docker", "run", "-p", "127.0.0.1:1:8000", "a"],
        ["docker", "run", "-p", "127.0.0.1:1:8000", "b"],
    ]
