"""Unit tests for the host-side rewrite of docker-internal LLM base URLs.

The runner process itself runs on the host (tmux), but LLM_BASE_URL is written
for the agent container. `host.docker.internal` only resolves on the host when
Docker Desktop's "/etc/hosts" integration is enabled, so the pre-flight probe
must fall back to loopback.
"""

from __future__ import annotations

import pytest

from sciencehands.app.base_runner import _host_reachable_base_url


@pytest.fixture
def unresolvable_docker_internal(monkeypatch):
    def _fake_gethostbyname(host: str) -> str:
        if host.endswith("docker.internal"):
            raise OSError("Name or service not known")
        return "127.0.0.1"

    monkeypatch.setattr(
        "sciencehands.app.base_runner.socket.gethostbyname", _fake_gethostbyname
    )


@pytest.fixture
def resolvable_docker_internal(monkeypatch):
    monkeypatch.setattr(
        "sciencehands.app.base_runner.socket.gethostbyname", lambda host: "192.168.65.2"
    )


def test_rewrites_unresolvable_docker_internal_to_loopback(unresolvable_docker_internal):
    assert (
        _host_reachable_base_url("http://host.docker.internal:4000/")
        == "http://127.0.0.1:4000/"
    )


def test_preserves_path_and_scheme(unresolvable_docker_internal):
    assert (
        _host_reachable_base_url("https://host.docker.internal:4000/v1")
        == "https://127.0.0.1:4000/v1"
    )


def test_defaults_port_omitted(unresolvable_docker_internal):
    assert (
        _host_reachable_base_url("http://host.docker.internal/") == "http://127.0.0.1/"
    )


def test_leaves_docker_internal_alone_when_it_resolves(resolvable_docker_internal):
    url = "http://host.docker.internal:4000/"
    assert _host_reachable_base_url(url) == url


def test_leaves_other_hosts_untouched(unresolvable_docker_internal):
    for url in (
        "http://127.0.0.1:4000/",
        "https://api.openai.com/v1",
        "http://litellm.internal.example.com:4000",
    ):
        assert _host_reachable_base_url(url) == url


@pytest.mark.parametrize("value", [None, ""])
def test_handles_empty_base_url(value):
    assert _host_reachable_base_url(value) == value


def test_handles_malformed_base_url(unresolvable_docker_internal):
    assert _host_reachable_base_url("not-a-url") == "not-a-url"
