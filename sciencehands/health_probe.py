"""In-container half of the setup health check (``sciencehands init`` / ``doctor``).

Runs inside the agent-server image, so it reaches the LLM proxy and starts MCP
servers the way an agent does: same network, same Python, same mounted
secrets. Stdlib only, and fed to the image's Python on stdin rather than
imported from it, so it also works on images built before this file existed.

Input: ``SCIENCEHANDS_HEALTH_SPEC`` (JSON) names what to check. Output: one
``MARKER`` line on stdout holding a JSON list of results; everything else the
image prints (logs, banners) is ignored by the host side.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from typing import Any, Dict, List, Optional

MARKER = "SCIENCEHANDS_HEALTH "
SPEC_ENV = "SCIENCEHANDS_HEALTH_SPEC"
LITELLM_PREFIX = "litellm_proxy/"
LLM_TIMEOUT_S = 120
MCP_TIMEOUT_S = 120

_HTTP_HINTS = {
    # LiteLLM answers an unknown model with 400, and some setups a bad key too.
    400: "check that LLM_MODEL is a model_name your LiteLLM proxy serves, and LLM_API_KEY",
    401: "check LLM_API_KEY",
    403: "check LLM_API_KEY and that the key may use this model",
    404: "check LLM_BASE_URL (and that LLM_MODEL is served there)",
}


def _result(name: str, status: str, detail: str) -> Dict[str, str]:
    return {"name": name, "status": status, "detail": detail}


def check_llm(env: Dict[str, str]) -> Dict[str, str]:
    """One small completion against the configured model, through the proxy."""
    base = (env.get("LLM_BASE_URL") or "").rstrip("/")
    model = env.get("LLM_MODEL") or ""
    if model.startswith(LITELLM_PREFIX):
        model = model[len(LITELLM_PREFIX):]
    if not base or not model:
        return _result("LLM", "error", "LLM_BASE_URL or LLM_MODEL is not set")
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": "Reply with OK."}],
        "max_tokens": 16,
    }).encode()
    request = urllib.request.Request(
        f"{base}/chat/completions",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {env.get('LLM_API_KEY', '')}",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=LLM_TIMEOUT_S) as response:
            response.read()
    except urllib.error.HTTPError as e:
        text = e.read().decode(errors="replace").strip().replace("\n", " ")[:300]
        hint = _HTTP_HINTS.get(e.code, "check the proxy's logs")
        return _result(
            "LLM", "error",
            f"{model} at {base} returned HTTP {e.code}: {hint}. Proxy said: {text}",
        )
    except (urllib.error.URLError, OSError) as e:
        reason = getattr(e, "reason", e)
        return _result(
            "LLM", "error",
            f"cannot reach {base} from the agent container ({reason}). LLM_BASE_URL "
            "must be the proxy's address as seen from inside a container (e.g. "
            "http://host.docker.internal:4000/), and the proxy must be running.",
        )
    return _result("LLM", "ok", f"{model} answered a test request via {base}")


def _drain(stream, sink) -> None:
    for line in iter(stream.readline, b""):
        sink(line)


def check_mcp(
    name: str, argv: List[str], timeout: float = MCP_TIMEOUT_S,
    smoke: Optional[List[Dict[str, str]]] = None,
) -> Dict[str, str]:
    """Start an MCP stdio server, initialize it and list its tools."""
    label = f"MCP server {name}"
    try:
        proc = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
    except OSError as e:
        return _result(label, "error", f"could not start: {e}")
    lines: "queue.Queue[bytes]" = queue.Queue()
    stderr_tail: deque = deque(maxlen=15)
    threading.Thread(target=_drain, args=(proc.stdout, lines.put), daemon=True).start()
    threading.Thread(target=_drain, args=(proc.stderr, stderr_tail.append), daemon=True).start()
    deadline = time.monotonic() + timeout

    def send(message: Dict[str, Any]) -> None:
        proc.stdin.write((json.dumps(message) + "\n").encode())
        proc.stdin.flush()

    def reply(request_id: int) -> Optional[Dict[str, Any]]:
        while time.monotonic() < deadline:
            try:
                line = lines.get(timeout=0.5)
            except queue.Empty:
                if proc.poll() is not None and lines.empty():
                    return None
                continue
            try:
                message = json.loads(line)
            except ValueError:
                continue  # a stray non-protocol line; the protocol ones are JSON
            if isinstance(message, dict) and message.get("id") == request_id:
                return message
        return None

    def failure(what: str) -> Dict[str, str]:
        code = proc.poll()
        state = f"exited with code {code}" if code is not None else f"no reply in {int(timeout)}s"
        tail = b"".join(stderr_tail).decode(errors="replace").strip()
        detail = f"{what}: {state}"
        if tail:
            detail += f". Last output:\n{tail[-1200:]}"
        return _result(label, "error", detail)

    try:
        send({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "sciencehands-health", "version": "1"},
            },
        })
        init = reply(1)
        if init is None:
            return failure("did not answer initialize")
        if "error" in init:
            return _result(label, "error", f"initialize failed: {init['error']}")
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        listed = reply(2)
        if listed is None:
            return failure("did not answer tools/list")
        if "error" in listed:
            return _result(label, "error", f"tools/list failed: {listed['error']}")
        tools = (listed.get("result") or {}).get("tools") or []
        if smoke is not None:
            if not any(t.get("name") == "hpc_user_info" for t in tools if isinstance(t, dict)):
                smoke.append(_result("HPC credentials", "error", "hpc_user_info tool is not available"))
            else:
                deadline = time.monotonic() + timeout
                try:
                    send({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                          "params": {"name": "hpc_user_info", "arguments": {}}})
                    response = reply(3)
                except (BrokenPipeError, OSError):
                    response = None
                smoke.append(_hpc_smoke_result(response))
        return _result(label, "ok", f"started and listed {len(tools)} tools")
    except (BrokenPipeError, OSError):
        return failure("closed its input")
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def _hpc_smoke_result(response: Optional[Dict[str, Any]]) -> Dict[str, str]:
    label = "HPC credentials"
    if response is None:
        return _result(label, "error", "hpc_user_info did not reply")
    if "error" in response:
        return _result(label, "error", "hpc_user_info request failed; check server logs and HPC configuration")
    result = response.get("result")
    if not isinstance(result, dict) or result.get("isError"):
        return _result(label, "error", "hpc_user_info failed; check server logs and HPC configuration")
    data = result.get("structuredContent")
    if not isinstance(data, dict):
        for item in result.get("content") or []:
            if isinstance(item, dict) and item.get("type") == "text":
                try:
                    data = json.loads(item.get("text", ""))
                except (TypeError, ValueError):
                    continue
                break
    if isinstance(data, dict) and isinstance(data.get("data"), dict):
        data = data["data"]
    if not isinstance(data, dict) or data.get("success") is not True:
        return _result(label, "error", "hpc_user_info failed; check credentials, network and HPC server logs")
    if not isinstance(data.get("user"), str) or not data["user"].strip() \
            or not isinstance(data.get("home"), str) or not data["home"].startswith("/"):
        return _result(label, "error", "hpc_user_info returned no authenticated user or home directory")
    return _result(label, "ok", "hpc_user_info authenticated and queried the login node")


def main() -> int:
    spec = json.loads(os.environ.get(SPEC_ENV) or "{}")
    results = []
    if spec.get("llm"):
        for model in spec.get("models", [os.environ.get("LLM_MODEL", "")]):
            result = check_llm({**os.environ, "LLM_MODEL": model})
            if model:
                result["name"] = f"LLM [{model}]"
            results.append(result)
    for server in spec.get("mcp") or []:
        smoke: Optional[List[Dict[str, str]]] = [] if server.get("hpc_smoke") else None
        startup = check_mcp(server["name"], server["argv"], smoke=smoke)
        results.append(startup)
        if smoke is not None:
            results.extend(smoke or [_result("HPC credentials", "skipped", "server did not start")])
    sys.stdout.write(MARKER + json.dumps(results) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
