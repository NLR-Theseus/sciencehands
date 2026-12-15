"""Exercise runtime budget refresh through a real Docker agent-server.

The local OpenAI-compatible endpoint makes the two completion requests
deterministic. The agent-server, SDK run loop, ThinkTool, bind-mounted budget
file, and host runner are not mocked. Build the agent-server image from this
checkout before setting ``SCIENCEHANDS_AGENT_SERVER_IMAGE`` to run the test.

On Linux, if host.docker.internal does not resolve in the container, run:
    export SCIENCEHANDS_RUNTIME_STATUS_TEST_LLM_HOST="$(docker network inspect bridge --format '{{(index .IPAM.Config 0).Gateway}}')"
    uv run pytest tests/app/test_runtime_status_live.py::test_runtime_status_refreshes_in_live_agent_server --run-integration -q -s

The override points this test's local LLM endpoint at the host bridge gateway.
See README_DEVELOPERS.md, "Docker tests on Linux", for network assumptions.

Two setup messages make the initial request cross 50% event utilization and
the post-ThinkTool request cross 75%, so both receive status without compaction.
"""

from __future__ import annotations

import json
import os
import re
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from openhands.sdk import Agent, Conversation, LLM, RemoteConversation
from openhands.sdk.conversation.exceptions import ConversationRunError
from openhands.sdk.context.condenser.llm_summarizing_condenser import (
    LLMSummarizingCondenser,
)
from sciencehands.app.loopback_workspace import LoopbackDockerWorkspace as DockerWorkspace

from sciencehands.app.base_runner import _ConversationRunner
from sciencehands.common import detect_platform
from sciencehands.runtime_status import (
    BUDGET_PATH_ENV,
    CONTAINER_BUDGET_DIR,
    RUNTIME_STATUS_ENV,
)
from tests.live_support import temporary_environment

pytestmark = [
    pytest.mark.integration,
    pytest.mark.docker,
    pytest.mark.network,
    pytest.mark.slow,
]

_RUN_TIMEOUT_ENV = "SCIENCEHANDS_RUN_TIMEOUT_SECONDS"
_TEST_LLM_HOST_ENV = "SCIENCEHANDS_RUNTIME_STATUS_TEST_LLM_HOST"


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            item.get("text", "")
            for item in content
            if isinstance(item, dict) and isinstance(item.get("text"), str)
        )
    return ""


def _remaining_seconds(request: dict[str, Any]) -> float:
    status_text = "\n".join(
        _message_text(message.get("content"))
        for message in request.get("messages", [])
        if isinstance(message, dict)
    )
    match = re.search(
        r"Estimated host wait timeout remaining: ([0-9.]+) seconds",
        status_text,
    )
    assert match is not None, "completion request did not contain runtime status"
    return float(match.group(1))


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("0.0.0.0", 0))
        return int(sock.getsockname()[1])


def test_runtime_status_refreshes_in_live_agent_server(tmp_path: Path) -> None:
    server_image = os.getenv("SCIENCEHANDS_AGENT_SERVER_IMAGE")
    if not server_image:
        pytest.skip("SCIENCEHANDS_AGENT_SERVER_IMAGE is required for this live test")

    budget_dir = tmp_path / "runtime-status"
    budget_dir.mkdir(mode=0o755)
    budget_file = budget_dir / "run.json"
    requests_seen: list[dict[str, Any]] = []
    initial_budget_seconds: list[float] = []
    initial_deadline_unix: list[float] = []
    request_lock = threading.Lock()
    first_request_received = threading.Event()
    release_first_response = threading.Event()

    class CompletionHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            request = json.loads(self.rfile.read(length))
            with request_lock:
                requests_seen.append(request)
                request_number = len(requests_seen)

            if request_number == 1:
                initial_budget = json.loads(budget_file.read_text())
                initial_budget_seconds.append(
                    initial_budget["deadline_unix"] - time.time()
                )
                initial_deadline_unix.append(initial_budget["deadline_unix"])
                first_request_received.set()
                if not release_first_response.wait(timeout=120):
                    self.send_error(504, "Test did not renew the host wait deadline")
                    return
                response = {
                    "id": "runtime-status-tool-call",
                    "object": "chat.completion",
                    "created": int(time.time()),
                    "model": "gpt-4o",
                    "choices": [{
                        "index": 0,
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [{
                                "id": "runtime-status-think",
                                "type": "function",
                                "function": {
                                    "name": "think",
                                    "arguments": json.dumps({
                                        "thought": "Continue and report the latest runtime status."
                                    }),
                                },
                            }],
                        },
                    }],
                    "usage": {
                        "prompt_tokens": 1,
                        "completion_tokens": 1,
                        "total_tokens": 2,
                    },
                }
            else:
                response = {
                    "id": "runtime-status-final",
                    "object": "chat.completion",
                    "created": int(time.time()),
                    "model": "gpt-4o",
                    "choices": [{
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": "Runtime status refreshed.",
                        },
                    }],
                    "usage": {
                        "prompt_tokens": 1,
                        "completion_tokens": 1,
                        "total_tokens": 2,
                    },
                }

            body = json.dumps(response).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    llm_server = ThreadingHTTPServer(("0.0.0.0", 0), CompletionHandler)
    server_thread = threading.Thread(target=llm_server.serve_forever, daemon=True)
    server_thread.start()
    llm_host = os.getenv(_TEST_LLM_HOST_ENV, "host.docker.internal")
    llm = LLM(
        model="openai/gpt-4o",
        base_url=f"http://{llm_host}:{llm_server.server_port}/v1",
        api_key=SecretStr("runtime-status-live-test"),
        usage_id="runtime-status-live-test",
        num_retries=0,
        timeout=120,
        max_output_tokens=128,
        stream=False,
        drop_params=True,
    )

    try:
        with temporary_environment(
            **{
                _RUN_TIMEOUT_ENV: "30",
                RUNTIME_STATUS_ENV: "true",
                BUDGET_PATH_ENV: f"{CONTAINER_BUDGET_DIR}/run.json",
            }
        ):
            with DockerWorkspace(
                server_image=server_image,
                host_port=_free_port(),
                platform=detect_platform(),
                volumes=[
                    f"{budget_dir.resolve()}:{CONTAINER_BUDGET_DIR}:ro",
                ],
                forward_env=[RUNTIME_STATUS_ENV, BUDGET_PATH_ENV],
            ) as workspace:
                conversation = Conversation(
                    agent=Agent(
                        llm=llm,
                        tools=[],
                        include_default_tools=["ThinkTool"],
                        condenser=LLMSummarizingCondenser(
                            llm=llm.model_copy(update={"usage_id": "condenser"}),
                            max_tokens=100_000,
                            max_size=8,
                            keep_first=2,
                        ),
                    ),
                    workspace=workspace,
                    visualizer=None,
                    max_iteration_per_run=3,
                )
                assert isinstance(conversation, RemoteConversation)
                runner = _ConversationRunner(
                    conversation,
                    "runtime-status-live-test",
                    runtime_budget_path=budget_file,
                )
                try:
                    conversation.send_message("This is a runtime budget integration test.")
                    conversation.send_message("Wait for the task in the next message.")
                    conversation.send_message(
                        "Use ThinkTool once, then finish the task."
                    )
                    runner.ensure_running("runtime-status-live-test")
                    assert first_request_received.wait(timeout=60), (
                        "agent-server did not send its initial completion request"
                    )

                    deadline = time.monotonic() + 45
                    while runner.is_alive and time.monotonic() < deadline:
                        time.sleep(0.1)
                    assert not runner.is_alive, (
                        "the initial 30-second host wait did not time out"
                    )
                    with pytest.raises(ConversationRunError, match="timed out"):
                        runner.check_exception()

                    original_deadline_unix = initial_deadline_unix[0]
                    runner.ensure_running("renewed-runtime-status-live-test")
                    renewed_deadline = time.monotonic() + 10
                    while time.monotonic() < renewed_deadline:
                        current_deadline_unix = json.loads(budget_file.read_text())[
                            "deadline_unix"
                        ]
                        if current_deadline_unix > original_deadline_unix + 20:
                            break
                        time.sleep(0.05)
                    else:
                        pytest.fail("host runner did not renew the budget file")
                    release_first_response.set()

                    deadline = time.monotonic() + 120
                    while runner.is_alive and time.monotonic() < deadline:
                        time.sleep(0.1)
                    assert not runner.is_alive, "live agent-server run did not finish"
                    runner.check_exception()
                finally:
                    release_first_response.set()
                    conversation.close()

        assert len(requests_seen) == 2, (
            "expected one completion before and one after the ThinkTool call"
        )
        assert 20 <= initial_budget_seconds[0] <= 30
        initial_remaining = _remaining_seconds(requests_seen[0])
        refreshed_remaining = _remaining_seconds(requests_seen[1])
        assert 10 <= initial_remaining <= 30
        assert 10 <= refreshed_remaining <= 30
        for request, headroom in zip(requests_seen, [4, 2]):
            status_blocks = [
                _message_text(message.get("content"))
                for message in request["messages"]
                if "<runtime_status>" in _message_text(message.get("content"))
            ]
            assert len(status_blocks) == 1
            assert f"Events before compression threshold: {headroom}" in status_blocks[0]
    finally:
        release_first_response.set()
        llm_server.shutdown()
        llm_server.server_close()
        server_thread.join(timeout=5)
