"""Give the agent container's user access to host files without widening host access.

The agent-server image runs as ``AGENT_UID``. On native Linux Docker a bind mount
keeps host ownership and mode, so that user can neither write a host-owned
directory nor read a ``0600`` credential, and the host user cannot delete what the
container writes. Docker Desktop (macOS, and its Linux VM) maps ownership through
its file sharing, so none of this applies there.

Two tools, chosen per need:

* ``grant_agent_dir_access`` — for a directory the container *writes* (the
  conversation store). On native Linux, a default POSIX ACL grants the agent and
  the host user full access and everyone else none. Anywhere that cannot be done
  safely it falls back to the historical ``0777``.
* ``copy_into_container`` — for credentials the container only *reads*. Copied in
  after start-up, owned by the agent user with their original modes, so a ``0600``
  key stays ``0600`` (``sfapi_client`` refuses anything else). Same on every
  platform, and nothing on the host is made more readable.
"""

from __future__ import annotations

import functools
import io
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Callable, Iterable, Optional, Tuple

#: uid/gid of the ``openhands`` user in the agent-server image.
AGENT_UID = 10001
AGENT_GID = 10001

Runner = Callable[..., subprocess.CompletedProcess]


def _warn(message: str) -> None:
    print(f"[runner] {message}", file=sys.stderr)


NOT_NATIVE_LINUX = "not native Linux"
DOCKER_DESKTOP = "Docker Desktop maps file ownership itself"
#: Blockers under which 0777 is the platform's normal behaviour, not a downgrade.
_EXPECTED = (NOT_NATIVE_LINUX, DOCKER_DESKTOP)
_INFO_FORMAT = "{{json .SecurityOptions}}|{{.OperatingSystem}}"


def acl_blocker(
    *, system: str, has_setfacl: bool, docker_info: Optional[str],
) -> Optional[str]:
    """Why an agent ACL cannot be used, or None when it can.

    ``docker_info`` is ``docker info --format _INFO_FORMAT`` output, or None when
    Docker could not be queried. Native Linux only, and only when container uid
    10001 *is* host uid 10001: rootless Docker and user-namespace remapping shift
    container uids, so an ACL for 10001 would grant the wrong user and lock the
    agent out.
    """
    if system != "Linux":
        return NOT_NATIVE_LINUX
    if not has_setfacl:
        return "setfacl is not installed (package: acl)"
    if docker_info is None:
        return "could not query Docker"
    options, _, operating_system = docker_info.strip().partition("|")
    if "docker desktop" in operating_system.lower():
        return DOCKER_DESKTOP
    try:
        security = " ".join(json.loads(options) or [])
    except ValueError:
        security = options
    if "rootless" in security or "userns" in security:
        return "container uids are remapped (rootless or userns-remap Docker)"
    return None


@functools.lru_cache(maxsize=1)
def host_acl_blocker() -> Optional[str]:
    """``acl_blocker`` for this host and Docker daemon, queried once per process."""
    system = platform.system()
    if system != "Linux":
        return acl_blocker(system=system, has_setfacl=False, docker_info=None)
    try:
        info: Optional[str] = subprocess.run(
            ["docker", "info", "--format", _INFO_FORMAT],
            check=True, capture_output=True, text=True, timeout=30,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        info = None
    return acl_blocker(
        system=system, has_setfacl=shutil.which("setfacl") is not None, docker_info=info,
    )


def grant_agent_dir_access(
    path: Path,
    *,
    blocker: Callable[[], Optional[str]] = host_acl_blocker,
    run: Runner = subprocess.run,
) -> None:
    """Let the agent container create, and the host user delete, entries in ``path``.

    ``path`` must be owned by the current user. Inherited by entries the container
    creates later, so they stay deletable from the host.
    """
    reason = blocker()
    if reason is None:
        # Named entries for both users; one entry when they are the same uid,
        # since setfacl rejects a duplicate.
        users = dict.fromkeys([AGENT_UID, os.getuid()])
        named = "".join(f"u:{uid}:rwx," for uid in users)
        entries = f"u::rwx,{named}g::---,m::rwx,o::---"
        defaults = ",".join(f"d:{entry}" for entry in entries.split(","))
        try:
            run(
                ["setfacl", "--set", f"{entries},{defaults}", str(path)],
                check=True, capture_output=True, text=True, timeout=30,
            )
            return
        except (OSError, subprocess.SubprocessError) as exc:
            detail = getattr(exc, "stderr", "") or str(exc)
            reason = f"setfacl failed: {detail.strip()}"
    if reason not in _EXPECTED:
        _warn(
            f"{path}: falling back to mode 0777 ({reason}); other local users "
            "can modify this conversation store."
        )
    path.chmod(0o777)


def _tar_for(copies: Iterable[Tuple[Path, str]]) -> bytes:
    """A tar of each host source at its container path, owned by the agent."""

    def _as_agent(info: tarfile.TarInfo) -> tarfile.TarInfo:
        info.uid, info.gid = AGENT_UID, AGENT_GID
        info.uname = info.gname = "openhands"
        if info.isdir():
            info.mode |= 0o700
        return info

    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", dereference=True) as tar:
        for source, destination in copies:
            tar.add(str(source), arcname=destination.lstrip("/"), filter=_as_agent)
    return buffer.getvalue()


def copies_stamp(copies: Iterable[Tuple[Path, str]]) -> tuple:
    """Path, mtime and size of every file under the copies' host sources.

    Two equal stamps mean nothing to copy again. A file that cannot be read
    still counts, as an entry without mtime and size, so a later fix is seen.
    """
    entries: list[tuple] = []
    for source, _ in copies:
        files = [source]
        if source.is_dir():
            files = sorted(
                Path(root) / name
                for root, dirs, names in os.walk(source)
                for name in [*dirs, *names]
            )
        for path in files:
            try:
                st = path.stat()
                entries.append((str(path), st.st_mtime_ns, st.st_size))
            except OSError:
                entries.append((str(path), None, None))
    return tuple(entries)


def copy_into_container(
    container_id: Optional[str],
    copies: Iterable[Tuple[Path, str]],
    *,
    run: Runner = subprocess.run,
) -> None:
    """Copy host credentials into a running container, owned by the agent user.

    The content travels over stdin, never in an argument, so it does not appear
    in ``docker`` process listings.
    """
    copies = list(copies)
    if not copies:
        return
    if not container_id:
        raise RuntimeError(
            "cannot copy credentials into the agent container: its id is unknown"
        )
    destinations = [destination for _, destination in copies]
    result = run(
        ["docker", "exec", "-i", "-u", "0", container_id,
         "tar", "-C", "/", "-xf", "-", "--same-owner", "--same-permissions",
         "--no-overwrite-dir"],
        input=_tar_for(copies), capture_output=True, timeout=120,
    )
    if result.returncode != 0:
        stderr = result.stderr.decode(errors="replace") if isinstance(
            result.stderr, bytes) else (result.stderr or "")
        raise RuntimeError(
            f"copying credentials into the agent container failed for "
            f"{', '.join(destinations)}: {stderr.strip()}"
        )
