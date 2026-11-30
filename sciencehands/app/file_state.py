"""Small process-safe primitives for runtime metadata and lifecycle ownership."""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

_local = threading.local()


@contextmanager
def lock(path: Path, *, blocking: bool = True) -> Iterator[None]:
    path = path.resolve()
    held = getattr(_local, "held", None)
    if held is None:
        held = _local.held = set()
    if path in held:
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
        try:
            fcntl.flock(handle, flags)
        except BlockingIOError as exc:
            raise RuntimeError(f"Lifecycle state is owned by another process: {path}") from exc
        held.add(path)
        try:
            yield
        finally:
            held.remove(path)
            fcntl.flock(handle, fcntl.LOCK_UN)


def metadata_lock(path: Path):
    return lock(path.with_name(path.name + ".lock"))


def atomic_write(path: Path, payload: dict, *, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if mode is None:
        mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
            os.chmod(temporary, mode)
            os.replace(temporary, path)
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            temporary.unlink(missing_ok=True)
