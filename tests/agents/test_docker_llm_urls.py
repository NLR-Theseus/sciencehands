import pytest

from tests.agents.test_odr_docker_ca import _configured_llm_base_url
from tests.live_support import configured_llm_base_url, validate_llm_base_url


@pytest.mark.parametrize("url", [
    "http://172.17.0.1:4000/",
    "http://172.17.0.1:4000/v1",
    "https://proxy.example/v1",
    "http://host.docker.internal:4000/v1",
    "http://[fd00::1]:4000/v1",
])
def test_llm_base_url_accepts_reachable_addresses(url):
    assert validate_llm_base_url(url) == url.rstrip("/")


@pytest.mark.parametrize("url", [
    "", "172.17.0.1:4000", "ftp://172.17.0.1:4000",
    "http:///v1", "http://host:bad", "http://host:65536", "http://host:0",
])
def test_llm_base_url_rejects_invalid_urls(url):
    with pytest.raises(ValueError):
        validate_llm_base_url(url)


@pytest.mark.parametrize("override", [None, "http://172.18.0.1:4000/v1"])
def test_odr_url_overrides_take_precedence(override):
    gateway_url = "http://172.17.0.1:4000/"
    environ = {"LLM_BASE_URL": gateway_url}
    if override:
        environ["ODR_CA_TEST_BASE_URL"] = override
        environ["ODR_MCP_TEST_BASE_URL"] = override
    expected = (override or gateway_url).rstrip("/")
    assert configured_llm_base_url(environ, override_var="ODR_MCP_TEST_BASE_URL") == expected
    assert _configured_llm_base_url(environ) == expected


def test_odr_url_defaults_are_preserved():
    expected = "http://host.docker.internal:4000/v1"
    assert configured_llm_base_url({}, override_var="ODR_MCP_TEST_BASE_URL") == expected
    assert _configured_llm_base_url({}) == expected


def test_configured_llm_base_url_rejects_invalid_environment_url():
    with pytest.raises(ValueError, match="Invalid LiteLLM URL"):
        configured_llm_base_url({"LLM_BASE_URL": "http://host:bad"})
