"""Agent containers whose API port is reachable only from this host.

The agent server inside each container has no API key and runs any shell
command it is sent. The pinned OpenHands SDK's ``DockerWorkspace`` publishes
its port with ``-p PORT:8000``, and Docker binds a port given without an
address on every host interface, so anyone who could reach the host over the
network could control the agent and read the credentials mounted into it.

``LoopbackDockerWorkspace`` publishes the port on ``127.0.0.1`` instead, the
only address ScienceHands connects to, and checks with ``docker port`` that
nothing else is bound before the agent runs. Newer SDK releases publish on
loopback by default; the rewrite leaves an address that is already given alone.
"""

from __future__ import annotations

import subprocess
import threading
from typing import Any, List

from openhands.workspace import DockerWorkspace
from openhands.workspace.docker import workspace as _sdk_workspace

LOOPBACK = "127.0.0.1"
CONTAINER_PORT = "8000/tcp"
_PUBLISH_FLAGS = ("-p", "--publish")

# The SDK looks up execute_command in its module when it starts a container, so
# the rewrite swaps that name while one container starts. A runner process
# starts one workspace at a time; the lock keeps the swap safe if that changes.
_start_lock = threading.Lock()


def _bind_loopback(spec: str) -> str:
    """``8080:8000`` -> ``127.0.0.1:8080:8000``; a spec with an address is kept."""
    return f"{LOOPBACK}:{spec}" if spec.count(":") == 1 else spec


def loopback_publish_args(argv: List[str]) -> List[str]:
    """Bind every port a ``docker run`` command publishes to loopback."""
    if argv[:2] != ["docker", "run"]:
        return argv
    out: List[str] = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in _PUBLISH_FLAGS and i + 1 < len(argv):
            out += [arg, _bind_loopback(argv[i + 1])]
            i += 2
            continue
        if arg.startswith("--publish="):
            arg = "--publish=" + _bind_loopback(arg.split("=", 1)[1])
        out.append(arg)
        i += 1
    return out


def published_addresses(container_id: str) -> List[str]:
    """Host addresses the container's API port is published on, e.g. ``127.0.0.1:38917``."""
    result = subprocess.run(
        ["docker", "port", container_id, CONTAINER_PORT],
        capture_output=True, text=True, timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"could not read the agent container's published ports: {result.stderr.strip()}"
        )
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def check_loopback_only(addresses: List[str]) -> None:
    exposed = [a for a in addresses if not a.startswith(f"{LOOPBACK}:")]
    if exposed or not addresses:
        raise RuntimeError(
            "The agent container's API port is published on "
            f"{', '.join(exposed) or 'no address'}, not only on {LOOPBACK}. "
            "Refusing to run the agent, since that API needs no key and runs any command."
        )


class LoopbackDockerWorkspace(DockerWorkspace):
    """``DockerWorkspace`` that publishes the agent server's port on 127.0.0.1 only."""

    def _start_container(self, image: str, context: Any) -> None:
        with _start_lock:
            # Read the SDK's function under the lock: read before it, an
            # overlapping start could take the other start's wrapper for the
            # original and leave it installed.
            original = _sdk_workspace.execute_command

            def execute_command(cmd: Any, *args: Any, **kwargs: Any) -> Any:
                if isinstance(cmd, list):
                    cmd = loopback_publish_args(cmd)
                return original(cmd, *args, **kwargs)

            _sdk_workspace.execute_command = execute_command
            try:
                super()._start_container(image, context)
            finally:
                _sdk_workspace.execute_command = original

        try:
            check_loopback_only(published_addresses(self._container_id or ""))
        except Exception:
            self.cleanup()
            raise
