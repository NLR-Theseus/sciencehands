"""Live Docker -> ODR MCP -> LiteLLM -> arXiv PDF integration test.

Run with an agent-server image containing ODR dependencies and a running host proxy:
    SCIENCEHANDS_AGENT_SERVER_IMAGE=<image> .venv/bin/python -m pytest \
        tests/agents/test_odr_docker_ca.py --run-integration -s

ODR_CA_TEST_SECRETS selects the host secrets.env (default: checkout secrets.env).
ODR_CA_TEST_CERTIFICATE overrides its CORPORATE_SSL_PATH.
ODR_CA_TEST_BASE_URL overrides LLM_BASE_URL, falling back to
http://host.docker.internal:4000/v1. HTTP(S) gateway-IP URLs are supported.
On Linux, the test probes hostname resolution inside the image and adds
host.docker.internal:host-gateway only when the hostname does not resolve.
ODR_CA_TEST_MODEL defaults to gpt-5-mini. This test incurs real model usage.
The checkout's ODR source is mounted read-only over the image's bundled copy.
"""

from __future__ import annotations

import asyncio
import json
import os
import platform
import shutil
import subprocess
import uuid
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import yaml
from dotenv import dotenv_values
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import TextContent

from sciencehands import settings
from sciencehands.app import base_runner
from sciencehands.common import load_yaml
from tests.agents.odr_mcp_tool_integration import _llm_base_url


PAPER_ID = "1706.03762"
PAPER_TITLE = "Attention Is All You Need"
TIMEOUT_SECONDS = 900
ODR_ROOT = "/tmp/sciencehands/thes_mcp/third_party/odr"

HOST_RESOLUTION_PROBE = """
import socket
import sys

try:
    socket.getaddrinfo("host.docker.internal", None)
except socket.gaierror:
    sys.exit(10)
"""


_PROBE_COMMAND = [
    "docker", "run", "--rm", "--user", "10001:10001",
    "--entrypoint", "/agent-server/.venv/bin/python",
]


def _docker_host_args(
    image: str,
    base_url: str,
    *,
    system: str | None = None,
    run=subprocess.run,
) -> list[str]:
    """``--add-host`` only where the image cannot resolve host.docker.internal."""
    if (system or platform.system()) != "Linux" or urlsplit(base_url).hostname != "host.docker.internal":
        return []
    result = run(
        [*_PROBE_COMMAND, image, "-c", HOST_RESOLUTION_PROBE],
        check=False, capture_output=True, text=True, timeout=30,
    )
    if result.returncode == 10:
        return ["--add-host", "host.docker.internal:host-gateway"]
    result.check_returncode()
    return []


def _configured_llm_base_url(environ=None) -> str:
    environ = os.environ if environ is None else environ
    return _llm_base_url(
        environ.get("ODR_CA_TEST_BASE_URL")
        or environ.get("LLM_BASE_URL")
        or "http://host.docker.internal:4000/v1"
    )


def _unexpected_probe(*args, **kwargs):
    raise AssertionError("Docker DNS probe is not needed")


@pytest.mark.parametrize(
    ("system", "base_url"),
    [
        ("Darwin", "http://host.docker.internal:4000/v1"),
        ("Windows", "http://host.docker.internal:4000/v1"),
        ("Linux", "http://localhost:4000/v1"),
        ("Linux", "http://172.17.0.1:4000/v1"),
    ],
)
def test_docker_host_args_without_probe(system, base_url):
    assert _docker_host_args(
        "test-image", base_url, system=system, run=_unexpected_probe,
    ) == []


@pytest.mark.parametrize("returncode", [0, 10, 125])
def test_docker_host_args_linux_probe(returncode):
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, returncode, stdout="", stderr="probe failed")

    url = "http://host.docker.internal:4000/v1"
    if returncode == 125:
        with pytest.raises(subprocess.CalledProcessError):
            _docker_host_args("test-image", url, system="Linux", run=run)
    else:
        expected = ["--add-host", "host.docker.internal:host-gateway"] if returncode == 10 else []
        assert _docker_host_args("test-image", url, system="Linux", run=run) == expected
    assert calls == [[*_PROBE_COMMAND, "test-image", "-c", HOST_RESOLUTION_PROBE]]


# Observe the real download in the server process; never substitute a response or
# initiate an independent download that could pass while ODR itself failed.
DOWNLOAD_PROBE = """
import json
import runpy
from pathlib import Path
from urllib.parse import urlsplit

import fitz
import requests

original_send = requests.Session.send

def observe_download(self, request, **kwargs):
    response = original_send(self, request, **kwargs)
    url = urlsplit(response.url)
    if (
        url.hostname in {"arxiv.org", "www.arxiv.org", "export.arxiv.org"}
        and "/pdf/" in url.path
        and "1706.03762" in url.path
        and response.ok
        and response.content.startswith(b"%PDF-")
    ):
        with fitz.open(stream=response.content, filetype="pdf") as document:
            text = " ".join(page.get_text() for page in document)
            pages = len(document)
        evidence = Path("/odr-evidence")
        (evidence / "paper.pdf").write_bytes(response.content)
        (evidence / "download.json").write_text(json.dumps({
            "url": response.url,
            "status": response.status_code,
            "bytes": len(response.content),
            "pages": pages,
            "text": text,
        }))
    return response

requests.Session.send = observe_download
runpy.run_module("thes_mcp.third_party.odr.mcp_server", run_name="__main__")
"""


@pytest.mark.docker
@pytest.mark.integration
@pytest.mark.network
@pytest.mark.llm
@pytest.mark.slow
def test_odr_docker_corporate_ca(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not shutil.which("docker"):
        pytest.skip("Docker is required")
    subprocess.run(["docker", "info"], check=True, capture_output=True, timeout=30)
    image = os.environ.get(
        "SCIENCEHANDS_AGENT_SERVER_IMAGE",
        settings.DEFAULT_AGENT_SERVER_IMAGE,
    )
    subprocess.run(
        ["docker", "image", "inspect", image],
        check=True, capture_output=True, timeout=30,
    )

    secrets_path = Path(os.environ.get(
        "ODR_CA_TEST_SECRETS", str(base_runner.PROJECT_ROOT / "secrets.env")
    )).expanduser()
    assert secrets_path.is_file(), f"Live test secrets file not found: {secrets_path}"
    host_secrets = dotenv_values(secrets_path)
    ca_path = os.environ.get("ODR_CA_TEST_CERTIFICATE") or host_secrets.get("CORPORATE_SSL_PATH")
    assert ca_path, "Set CORPORATE_SSL_PATH in host secrets or ODR_CA_TEST_CERTIFICATE"
    corporate_ca = Path(ca_path).expanduser().resolve(strict=True)
    api_key = (
        os.environ.get("LLM_API_KEY") or host_secrets.get("LLM_API_KEY")
    )
    assert api_key, "A LiteLLM API key is required in LLM_API_KEY or host secrets"
    base_url = _configured_llm_base_url()
    model = os.environ.get("ODR_CA_TEST_MODEL", "gpt-5-mini")
    # Give ODR only the credentials needed for this live test, not GitHub/HPC keys.
    settings.secrets_env_file().write_text("\n".join(
        f"export {key}={json.dumps(value)}" for key, value in {
            "CORPORATE_SSL_PATH": str(corporate_ca),
            "LLM_API_KEY": api_key,
            "LLM_BASE_URL": base_url,
            "LLM_MODEL": f"litellm_proxy/{model}",
            "LANGSMITH_TRACING": "false",
        }.items()
    ) + "\n", encoding="utf-8")
    settings.secrets_env_file().chmod(0o600)
    mounts_dir = tmp_path / "mounts"
    mounts_dir.mkdir()
    volumes = base_runner._agent_credential_volumes(mounts_dir)
    ca_volume = f"{corporate_ca}:{corporate_ca}:ro"
    assert ca_volume in volumes
    volumes = [
        volume for volume in volumes
        if ":/run/secrets/secrets.env:ro" in volume or volume == ca_volume
    ]

    odr_source = base_runner.PROJECT_ROOT / "thes_mcp/third_party/odr"
    volumes.append(f"{odr_source}:{ODR_ROOT}:ro")
    config = load_yaml(odr_source / "config.yaml")
    config.update(search_api="none", allow_clarification=False)
    for stage in ("summarization", "research", "compression", "final_report"):
        config[f"{stage}_model"] = f"openai:{model}"
        config[f"{stage}_model_max_tokens"] = 8192
    config_file = tmp_path / "config.yaml"
    config_file.write_text(yaml.safe_dump(config), encoding="utf-8")
    config_file.chmod(0o644)
    volumes.append(f"{config_file}:{ODR_ROOT}/config.yaml:ro")
    probe_file = tmp_path / "download_probe.py"
    probe_file.write_text(DOWNLOAD_PROBE, encoding="utf-8")
    probe_file.chmod(0o644)
    evidence_dir = tmp_path / "evidence"
    evidence_dir.mkdir()
    evidence_dir.chmod(0o777)
    volumes.extend([
        f"{probe_file}:/odr-download-probe.py:ro",
        f"{evidence_dir}:/odr-evidence",
    ])
    role = load_yaml(
        base_runner.PROJECT_ROOT
        / "sciencehands/agents/config/cosolver/default.yaml"
    )
    odr = role["odr_docker"]
    launch_args = [
        arg.replace("-m thes_mcp.third_party.odr.mcp_server", "/odr-download-probe.py")
        for arg in odr["args"]
    ]
    assert launch_args != odr["args"], "ODR launch command changed; update the download observer"
    container_name = f"sh-test-odr-ca-{uuid.uuid4().hex}"
    docker_args = [
        "run", "--rm", "-i", "--name", container_name, "--user", "10001:10001",
    ]
    docker_args.extend(_docker_host_args(image, base_url))
    for volume in volumes:
        docker_args.extend(["--volume", volume])
    docker_args.extend(["--entrypoint", odr["command"], image, *launch_args])
    stderr_path = tmp_path / "odr-stderr.log"
    report_path = evidence_dir / "report.md"

    async def exercise_mcp() -> None:
        with stderr_path.open("w", encoding="utf-8") as stderr:
            async with stdio_client(
                StdioServerParameters(command="docker", args=docker_args),
                errlog=stderr,
            ) as (read, write):
                async with ClientSession(
                    read, write,
                    read_timeout_seconds=timedelta(seconds=TIMEOUT_SECONDS),
                ) as session:
                    await session.initialize()
                    tools = await session.list_tools()
                    assert "conduct_deep_research" in {tool.name for tool in tools.tools}
                    result = await session.call_tool("conduct_deep_research", {
                        "query": (
                            f"Research exactly one paper: '{PAPER_TITLE}' "
                            f"(arXiv {PAPER_ID}). You MUST use academic_search with "
                            f"queries=['{PAPER_ID}'] and sources=['arxiv'] to "
                            "retrieve its PDF and full text. Do not rely on memory, "
                            "abstracts, or other papers. Summarize one finding from "
                            "the retrieved full text and cite its arxiv.org URL. "
                            "Search using the exact arXiv ID, not the title: title "
                            "searches return unrelated papers. Stop after retrieving "
                            "this one paper successfully. "
                            "Do not ask for clarification."
                        ),
                        "num_sections": 1,
                        "max_researcher_iterations": 3,
                        "max_react_tool_calls": 4,
                        "max_concurrent_research_units": 1,
                        "max_academic_search_results": 1,
                        "max_results_per_source": 1,
                    })
                    assert not result.isError, str(result.content)
                    report = "\n".join(
                        item.text for item in result.content if isinstance(item, TextContent)
                    )
                    report_path.write_text(report, encoding="utf-8")
                    assert "Error conducting research:" not in report, report
                    assert "[odr] Research completed but no report" not in report, report
                    assert len(report.strip()) >= 200, report
                    assert PAPER_ID in report and "arxiv.org" in report, report

    try:
        asyncio.run(asyncio.wait_for(exercise_mcp(), timeout=TIMEOUT_SECONDS + 30))
    finally:
        cleanup = subprocess.run(
            ["docker", "rm", "-f", container_name],
            capture_output=True, text=True, timeout=30,
        )
        if cleanup.returncode and "No such container" not in cleanup.stderr:
            pytest.fail(f"Could not clean up ODR container: {cleanup.stderr}")
        print(f"ODR logs: {stderr_path}\nODR evidence: {evidence_dir}")

    logs = stderr_path.read_text(encoding="utf-8")
    assert f"setting merged SSL CA bundle from {corporate_ca}" in logs
    assert "CORPORATE_SSL_PATH not found" not in logs
    assert "Research completed successfully" in logs
    assert f'HTTP Request: POST {base_url}/chat/completions "HTTP/1.1 200' in logs
    assert "Full Text (truncated to 10000 chars):" in logs
    download_file = evidence_dir / "download.json"
    assert download_file.is_file(), "ODR never downloaded an arXiv PDF; see server logs"
    download = json.loads(download_file.read_text(encoding="utf-8"))
    assert PAPER_ID in download["url"]
    assert download["status"] == 200
    assert download["bytes"] >= 10_000
    assert download["pages"] >= 1
    assert PAPER_TITLE.lower() in download["text"].lower()
    assert len(download["text"]) >= 1_000
    assert (evidence_dir / "paper.pdf").read_bytes().startswith(b"%PDF-")
    print(f"Verified live LiteLLM report and arXiv PDF: {download['url']} "
          f"({download['bytes']} bytes, {download['pages']} pages)")
