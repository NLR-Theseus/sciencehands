import argparse

import pytest

from tests.agents.odr_mcp_tool_integration import _llm_base_url, _parse_args
from tests.agents.test_odr_docker_ca import _configured_llm_base_url


@pytest.mark.parametrize("url", [
    "http://172.17.0.1:4000/",
    "http://172.17.0.1:4000/v1",
    "https://proxy.example/v1",
    "http://host.docker.internal:4000/v1",
    "http://[fd00::1]:4000/v1",
])
def test_llm_base_url_accepts_reachable_addresses(url):
    assert _llm_base_url(url) == url.rstrip("/")


@pytest.mark.parametrize("url", [
    "", "172.17.0.1:4000", "ftp://172.17.0.1:4000",
    "http:///v1", "http://host:bad", "http://host:65536", "http://host:0",
])
def test_llm_base_url_rejects_invalid_urls(url):
    with pytest.raises(argparse.ArgumentTypeError):
        _llm_base_url(url)


_ARGV = ["--image", "test-image"]


@pytest.mark.parametrize("override", [None, "http://172.18.0.1:4000/v1"])
def test_odr_url_overrides_take_precedence(override):
    gateway_url = "http://172.17.0.1:4000/"
    environ = {"LLM_BASE_URL": gateway_url}
    argv = list(_ARGV)
    if override:
        environ["ODR_CA_TEST_BASE_URL"] = override
        argv += ["--base-url", override]
    expected = (override or gateway_url).rstrip("/")
    assert _parse_args(argparse.ArgumentParser(), argv, environ).base_url == expected
    assert _configured_llm_base_url(environ) == expected


def test_odr_url_defaults_are_preserved():
    expected = "http://host.docker.internal:4000/v1"
    assert _parse_args(argparse.ArgumentParser(), _ARGV, {}).base_url == expected
    assert _configured_llm_base_url({}) == expected


def test_odr_cli_reports_invalid_environment_url(capsys):
    with pytest.raises(SystemExit) as exc:
        _parse_args(argparse.ArgumentParser(), _ARGV, {"LLM_BASE_URL": "http://host:bad"})
    assert exc.value.code == 2
    assert "Invalid LiteLLM URL" in capsys.readouterr().err
