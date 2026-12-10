"""Live Docker -> cosolver (computational_scientist_agent) -> HPC MCP integration test.

Builds the cosolver exactly as ``base_runner.run_agent_session`` does (role config,
identity class, developer overlay, credential mounts, ``DockerWorkspace``), then:

1. starts the HPC MCP server inside the agent-server container with a plain MCP
   client and checks that its tools are registered and return valid results, and
2. asks the agent to call the read-only HPC tools and checks the tool
   registrations, the tool observations, and the agent's reported result.

No Slurm job is submitted; only login-node commands run (``squeue``, ``module avail``).

Run with a secrets.env (``HPC_MCP_TEST_SECRETS``, default: checkout secrets.env), an
initialized HPC overlay (``thes_mcp/third_party/hpc``), and a running LiteLLM proxy:

    .venv/bin/python -m pytest tests/tools/test_hpc_mcp_live.py --run-integration -s

SCIENCEHANDS_AGENT_SERVER_IMAGE selects the image (default: settings image).
HPC_MCP_TEST_OUTPUT_DIR retains artifacts (default: pytest tmp_path).
This test spends LLM tokens and makes live HPC login-node calls.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from contextlib import ExitStack, contextmanager
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pytest
from dotenv import dotenv_values

from sciencehands import settings
from sciencehands.app import base_runner
from sciencehands.common import detect_platform, load_yaml
from tests.live_support import require_live_environment, restore_tmp_path_ownership

pytestmark = [
    pytest.mark.integration,
    pytest.mark.docker,
    pytest.mark.network,
    pytest.mark.llm,
    pytest.mark.slow,
]

ROLE = "cosolver"
IDENTITY_CLASS = "computational_scientist_agent"
IDENTITY = "HPCMCPSmokeTest"
PROJECT_NAME = "hpc-mcp-test"
CONTAINER_PROJECT = f"/workspace/project/{PROJECT_NAME}"
HPC_SOURCE = base_runner.PROJECT_ROOT / "thes_mcp" / "third_party" / "hpc"
INSTALLER_SCRIPT = (
    base_runner.PROJECT_ROOT
    / "third_party"
    / "sciencehands-awesome-contrib"
    / "scripts"
    / "unpack_sciencehands.py"
)
HPC_OVERLAY_VARIATION = os.environ.get("HPC_MCP_TEST_VARIATION", "SH_DEFAULT_TEAM_0")
# The image installs the checkout editable at /tmp/sciencehands, so this is what
# `python -m thes_mcp.third_party.hpc.mcp_server` imports inside the container.
CONTAINER_HPC_SOURCE = "/tmp/sciencehands/thes_mcp/third_party/hpc"
EXPECTED_TOOLS = {
    "hpc_user_info", "hpc_module_avail", "hpc_write_file", "hpc_upload_file",
    "hpc_download_file", "slurm_submit", "slurm_status", "slurm_command",
}
# A piped login-node command that previously failed with
# "Command error: Non-relative patterns are unsupported" when the SFAPI key was not
# mounted at SFAPI_KEY_PATH inside the container.
SQUEUE_COMMAND = "squeue -u $USER | head -n 5"
RESULT_PREFIX = "HPC_MCP_RESULT="
DEADLINE_SECONDS = 900

PROBE_SCRIPT = """
import asyncio, json, sys
from pathlib import Path
from fastmcp import Client

async def main(config_path, command):
    async with Client(json.loads(Path(config_path).read_text())) as client:
        tools = sorted(tool.name for tool in await client.list_tools())
        user_info = (await client.call_tool("hpc_user_info", {})).data
        squeue = (await client.call_tool("slurm_command", {"command": command})).data
    print(json.dumps({"tools": tools, "user_info": user_info, "squeue": squeue}))

asyncio.run(main(sys.argv[1], sys.argv[2]))
"""


def task_prompt() -> str:
    return f"""This is an automated HPC MCP tool check. Do not submit any Slurm jobs,
do not write or upload files to the HPC system, and do not read credentials.
Use ONLY the HPC MCP tools (not the terminal) for the steps below, in order:
1. Call hpc_user_info.
2. Call hpc_module_avail with keyword "python".
3. Call slurm_command with command exactly: {SQUEUE_COMMAND}
Do not retry a failed call more than once. Then finish with a final response whose
last line is a standalone line {RESULT_PREFIX}<JSON object> with keys "user",
"home", and "scratch" copied exactly from hpc_user_info, and "squeue_return_code"
copied exactly from the slurm_command result.
"""


def tool_matches(name: str, tool: str) -> bool:
    # With several MCP servers, fastmcp prefixes tool names with the server name.
    return name in {tool, f"hpc_{tool}"}


def observation_data(event: dict) -> dict | None:
    """Extract the structured JSON block from an SDK MCP observation."""
    for block in event.get("observation", {}).get("content", []):
        text = block.get("text", "").strip()
        if text.startswith("{"):
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict):
                return data.get("data", data) if set(data) == {"data"} else data
    return None


def tool_results(events: list[dict], tool: str) -> list[dict]:
    return [
        observation_data(event) or {}
        for event in events
        if "observation" in event and tool_matches(event.get("tool_name", ""), tool)
    ]


def registered_tool_names(events: list[dict]) -> set[str]:
    names: set[str] = set()

    def collect(value) -> None:
        if isinstance(value, dict):
            if isinstance(value.get("name"), str):
                names.add(value["name"])
            for item in value.values():
                collect(item)
        elif isinstance(value, list):
            for item in value:
                collect(item)

    for event in events:
        if isinstance(event.get("tools"), list):
            collect(event["tools"])
    return names


def final_response(events: list[dict]) -> str:
    replies = []
    for event in events:
        if event.get("tool_name") == "finish" and event.get("action"):
            replies.append(event["action"].get("message", ""))
        elif event.get("source") == "agent" and "llm_message" in event:
            replies.append("\n".join(
                block.get("text", "") for block in event["llm_message"]["content"]
            ))
    return replies[-1] if replies else ""


def check_user_info(data: dict, account: str | None) -> None:
    assert data.get("success") is True, f"hpc_user_info failed: {data}"
    assert data.get("user"), f"hpc_user_info returned no user: {data}"
    assert str(data.get("home", "")).startswith("/"), f"Invalid home: {data}"
    assert str(data.get("scratch", "")).startswith("/"), f"Invalid scratch: {data}"
    if account:
        assert data.get("account") == account, f"Unexpected Slurm account: {data}"


def check_squeue(data: dict) -> None:
    assert data.get("success") is True and data.get("return_code") == 0, (
        f"slurm_command failed: {data}"
    )
    assert "Command error" not in data.get("stdout", ""), data
    assert "JOBID" in data.get("stdout", ""), f"Unexpected squeue output: {data}"


def container_visible(path: str, volumes: list[str]) -> bool:
    """Whether a host path, as the container resolves it, is covered by a mount or copy."""
    container_path = base_runner.container_home_path(path)
    if container_path is None:
        return False
    target = Path(container_path)
    for volume in volumes:
        mount = Path(volume.split(":")[1])
        if target == mount or target.is_relative_to(mount):
            return True
    return False


def docker_llm_url(url: str | None) -> str | None:
    if not url:
        return url
    parsed = urlsplit(url.rstrip("/"))
    if parsed.hostname in {"localhost", "127.0.0.1", "0.0.0.0"}:
        return urlunsplit(parsed._replace(
            netloc=parsed.netloc.replace(parsed.hostname, "host.docker.internal", 1)
        ))
    return url.rstrip("/")


@contextmanager
def _ensure_hpc_overlay():
    """Unpack the default team overlay when HPC MCP is absent, then restore."""
    if (HPC_SOURCE / "mcp_server.py").is_file():
        yield
        return
    if not INSTALLER_SCRIPT.is_file():
        pytest.skip(
            f"HPC MCP server not found at {HPC_SOURCE} and installer missing at "
            f"{INSTALLER_SCRIPT}; initialize third_party/sciencehands-awesome-contrib first"
        )
    try:
        subprocess.run(
            [
                sys.executable,
                str(INSTALLER_SCRIPT),
                "--variation",
                HPC_OVERLAY_VARIATION,
                "--sciencehands-root",
                str(base_runner.paths.PACKAGE_ROOT),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=300,
        )
        assert (HPC_SOURCE / "mcp_server.py").is_file(), (
            f"Unpacking {HPC_OVERLAY_VARIATION} did not produce {HPC_SOURCE / 'mcp_server.py'}"
        )
        yield
    finally:
        restore = subprocess.run(
            [
                sys.executable,
                str(INSTALLER_SCRIPT),
                "--restore",
                "--sciencehands-root",
                str(base_runner.paths.PACKAGE_ROOT),
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=300,
        )
        if restore.returncode != 0:
            raise AssertionError(
                f"unpack_sciencehands.py --restore failed (rc={restore.returncode}): "
                f"{restore.stderr.strip() or restore.stdout.strip()}"
            )


@contextmanager
def conversation_deadline():
    def expired(_signum, _frame):
        raise TimeoutError(f"HPC MCP conversation exceeded {DEADLINE_SECONDS}s")

    previous = signal.signal(signal.SIGALRM, expired)
    signal.alarm(DEADLINE_SECONDS)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def test_cosolver_hpc_mcp_tools_in_docker(tmp_path: Path) -> None:
    from openhands.sdk import LLM, Conversation
    from openhands.workspace import DockerWorkspace
    from pydantic import SecretStr

    from sciencehands.agents import ScienceHandsAgent

    # --- Preflight ---------------------------------------------------------
    require_live_environment((), executables=("docker",))
    image = os.environ.get(
        "SCIENCEHANDS_AGENT_SERVER_IMAGE", settings.DEFAULT_AGENT_SERVER_IMAGE
    )
    subprocess.run(
        ["docker", "image", "inspect", image], check=True, capture_output=True, timeout=30
    )
    source_secrets = Path(os.environ.get(
        "HPC_MCP_TEST_SECRETS", str(base_runner.PROJECT_ROOT / "secrets.env")
    )).expanduser()
    if not source_secrets.is_file():
        pytest.skip(f"Live test secrets file not found: {source_secrets}")
    # Tests redirect SCIENCEHANDS_HOME; stage the real secrets where base_runner reads them.
    secrets_path = settings.secrets_env_file()
    secrets_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source_secrets, secrets_path)
    secrets_path.chmod(0o600)
    secrets = dotenv_values(secrets_path)
    backend = (secrets.get("HPC_BACKEND") or "sfapi").lower()
    llm_model = os.environ.get("LLM_MODEL") or secrets.get("LLM_MODEL") or "litellm_proxy/gpt-5-mini"
    llm_api_key = os.environ.get("LLM_API_KEY") or secrets.get("LLM_API_KEY")
    llm_base_url = docker_llm_url(
        os.environ.get("LLM_BASE_URL") or secrets.get("LLM_BASE_URL")
    )
    assert llm_api_key and llm_base_url, "Set LLM_API_KEY and LLM_BASE_URL in secrets.env"

    output = Path(os.environ.get("HPC_MCP_TEST_OUTPUT_DIR") or tmp_path).expanduser()
    output.mkdir(parents=True, exist_ok=True)
    project = Path(tempfile.mkdtemp(prefix="hpc-mcp-", dir=output))
    # The agent-server runs as uid=10001 and writes into the project mount.
    project.chmod(0o777)
    print(f"\nHPC MCP test artifacts: {project}", flush=True)

    with ExitStack() as stack:
        stack.enter_context(_ensure_hpc_overlay())
        stack.callback(restore_tmp_path_ownership, project, image=image)
        # --- Build the agent as base_runner does ---------------------------
        agent_config = load_yaml(
            base_runner.paths.PACKAGE_ROOT / "agents" / "config" / ROLE / "default.yaml"
        )
        container_package_root, overlay_volumes = base_runner._developer_overlay_resources()
        builder = ScienceHandsAgent(
            role=ROLE,
            execution_environment="default",
            docker_volume=container_package_root,
            project_root=CONTAINER_PROJECT,
            agent_config=agent_config,
            identity_class=IDENTITY_CLASS,
            identity=IDENTITY,
        )
        # _build_mcp() (not build_mcp_config()) is the path create() uses to merge identities.
        mcp_config = builder._build_mcp()
        assert {"cosolver", "hpc"} <= set(mcp_config["mcpServers"]), mcp_config
        hpc_server = mcp_config["mcpServers"]["hpc"]
        hpc_cmd = " ".join(hpc_server["args"])
        assert (
            "third_party/hpc/mcp_server.py" in hpc_cmd
            or "thes_mcp.third_party.hpc.mcp_server" in hpc_cmd
        ), hpc_cmd
        assert "launch-hpc-job" in {skill.name for skill in builder._build_agent_context().skills}
        (project / "mcp.json").write_text(
            json.dumps({"mcpServers": {"hpc": hpc_server}}), encoding="utf-8"
        )
        (project / "probe_hpc_mcp.py").write_text(PROBE_SCRIPT, encoding="utf-8")

        host_tmp = tmp_path / "credentials"
        host_tmp.mkdir()
        volumes = base_runner._agent_credential_volumes(host_tmp)
        credential_copies = base_runner._agent_credential_copies()
        if backend == "sfapi" and not secrets.get("SFAPI_CLIENT_ID"):
            key_path = secrets.get("SFAPI_KEY_PATH")
            assert key_path, "Set SFAPI_KEY_PATH in secrets.env"
            assert container_visible(key_path, [f"{s}:{d}" for s, d in credential_copies]), (
                f"SFAPI_KEY_PATH={key_path} is not copied into the agent container: "
                f"{credential_copies}"
            )
        elif backend == "ssh":
            assert secrets.get("SSH_HOST"), "Set SSH_HOST in secrets.env for HPC_BACKEND=ssh"
        volumes += overlay_volumes
        volumes += [
            f"{HPC_SOURCE}:{CONTAINER_HPC_SOURCE}:ro",
            f"{project}:{CONTAINER_PROJECT}",
        ]

        agent = builder.create(LLM(
            usage_id="sh_hpc_mcp_integration_test",
            model=builder.effective_agent_model(llm_model),
            base_url=llm_base_url,
            api_key=SecretStr(llm_api_key),
            drop_params=True,
            timeout=120,
            num_retries=1,
        ))

        events: list[dict] = []

        def capture(event) -> None:
            data = event.model_dump(mode="json")
            events.append(data)
            with (project / "events.jsonl").open("a", encoding="utf-8") as log:
                log.write(json.dumps(data) + "\n")

        with DockerWorkspace(
            server_image=image,
            forward_env=["MCP_TOOL_TIMEOUT_SECONDS"],
            platform=detect_platform(),
            volumes=volumes,
        ) as workspace:
            from sciencehands.app import container_access

            container_access.copy_into_container(workspace._container_id, credential_copies)
            # --- 1. MCP server starts and its tools work, independent of the LLM ---
            result = workspace.execute_command(shlex.join([
                "/agent-server/.venv/bin/python", f"{CONTAINER_PROJECT}/probe_hpc_mcp.py",
                f"{CONTAINER_PROJECT}/mcp.json", SQUEUE_COMMAND,
            ]), timeout=600)
            assert result.exit_code == 0 and not result.timeout_occurred, (
                f"HPC MCP probe failed:\n{result.stdout}\n{result.stderr}"
            )
            probe = json.loads(result.stdout.strip().splitlines()[-1])
            (project / "probe.json").write_text(json.dumps(probe, indent=2), encoding="utf-8")
            for tool in EXPECTED_TOOLS:
                assert any(tool_matches(name, tool) for name in probe["tools"]), (
                    f"{tool} not registered by the HPC MCP server: {probe['tools']}"
                )
            check_user_info(probe["user_info"], secrets.get("NERSC_ACCOUNT"))
            check_squeue(probe["squeue"])

            # --- 2. The agent sees the tools and gets valid results from them ---
            conversation = Conversation(
                agent=agent,
                workspace=workspace,
                callbacks=[capture],
                secrets={"LLM_API_KEY": llm_api_key},
                max_iteration_per_run=30,
            )
            try:
                with conversation_deadline():
                    conversation.send_message(task_prompt())
                    conversation.run()
            finally:
                # Reconcile remote events before closing the websocket callback.
                seen = {item["id"] for item in events}
                for event in conversation.state.events:
                    if event.id not in seen:
                        capture(event)
                conversation.close()

        registered = registered_tool_names(events)
        for tool in EXPECTED_TOOLS:
            assert any(tool_matches(name, tool) for name in registered), (
                f"{tool} not registered with the agent: {sorted(registered)}"
            )

        user_infos = [data for data in tool_results(events, "hpc_user_info") if data.get("success")]
        assert user_infos, f"No successful hpc_user_info call: {tool_results(events, 'hpc_user_info')}"
        check_user_info(user_infos[-1], secrets.get("NERSC_ACCOUNT"))
        modules = [data for data in tool_results(events, "hpc_module_avail") if data.get("success")]
        assert modules and modules[-1].get("output"), (
            f"No successful hpc_module_avail call: {tool_results(events, 'hpc_module_avail')}"
        )
        squeues = tool_results(events, "slurm_command")
        assert squeues, "Agent never called slurm_command"
        check_squeue(squeues[-1])
        assert not tool_results(events, "slurm_submit"), "Agent submitted a Slurm job"

        final = final_response(events)
        (project / "final_response.txt").write_text(final, encoding="utf-8")
        line = next(
            (line.strip() for line in final.splitlines() if line.strip().startswith(RESULT_PREFIX)),
            None,
        )
        assert line is not None, f"Final response omitted {RESULT_PREFIX}: {final}"
        reported = json.loads(line.removeprefix(RESULT_PREFIX))
        for key in ("user", "home", "scratch"):
            assert reported[key] == user_infos[-1][key], f"Agent reported incorrect {key}"
        assert reported["squeue_return_code"] == squeues[-1]["return_code"]
        print(
            f"\nPASS: user={reported['user']} scratch={reported['scratch']} "
            f"tools={len(registered)} artifacts={project}"
        )
