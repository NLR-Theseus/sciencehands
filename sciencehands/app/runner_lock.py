"""Runner liveness via an OS file lock.

A runner holds an exclusive ``flock`` on ``<workspace>/runner.lock`` for as long
as its process lives, and the OS drops the lock the moment that process exits,
however it exits: ``kill -9``, the OOM killer, or a crash before it could write
``crashed`` to ``status.json``. The daemon tests the lock without blocking: if it
can take the lock, nothing holds it and the runner is gone.

The tmux session is no substitute. The launcher outlives the runner by an hour
(``sleep 3600``, so an operator can attach), and a runner that died without
writing its own status kept reading ``running`` all that time.
"""

from __future__ import annotations

import fcntl
import os
from pathlib import Path
from typing import IO, Optional

LOCK_NAME = "runner.lock"

# Held for the life of the process; the OS releases it on exit.
_held: Optional[IO] = None


def hold(workspace_dir: str | Path) -> None:
    """Take this process's runner lock on ``workspace_dir``.

    Keep the lock inode stable: replacing it would let a second runner acquire
    a different lock while the first runner still owns the old inode.
    """
    global _held
    path = Path(workspace_dir) / LOCK_NAME
    f = open(path, "a+")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        raise
    f.seek(0)
    f.truncate()
    f.write(f"{os.getpid()}\n")
    f.flush()
    _held = f


def runner_alive(workspace_dir: str | Path) -> Optional[bool]:
    """Whether a live process holds ``workspace_dir``'s runner lock.

    None when there is no lock file: the runner has not got that far yet, or
    predates the lock. Callers then fall back to whatever they did before.
    """
    try:
        f = open(Path(workspace_dir) / LOCK_NAME)
    except FileNotFoundError:
        return None
    with f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(f, fcntl.LOCK_UN)
        return False
