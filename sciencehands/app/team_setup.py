"""Initialize team management on a repo (host-side, deterministic).

Installing the team-roster scaffold — the ``render_team.yaml`` workflow, its
render/sync scripts, and a generated ``team.json`` — is mechanical: copy files
in and open a PR. It needs no agent container and no LLM, so the daemon does it
directly on the host with plain git/gh when it is launched against a
team-management-enabled repo (see ``sciencehands.app.app``), optionally as a
standalone ``--init-only`` step.

The file/branch/PR logic lives in ``sciencehands/team/scaffold/install.sh`` so
it stays inspectable as a shell script. This module just clones the repo to a
temp dir and runs that script. It never raises: a failed setup must not stop
the daemon from starting.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Callable

from sciencehands import paths
from sciencehands.app import control
from sciencehands.github_host import clone_url, gh_cli_env

# Package data: the scaffold ships inside the wheel, so resolve it through the
# installed package rather than by walking up to a checkout that may not exist.
_INSTALL_SCRIPT = paths.PACKAGE_ROOT / "team" / "scaffold" / "install.sh"


def initialize_team_on_repo(
    repo: str,
    gh_token: str,
    *,
    log: Callable[[str], None] = print,
) -> bool:
    with control.lifecycle_lock(repo):
        if control.read_control(repo).is_held():
            log(f"[team-init] {repo} is held; leaving team setup pending")
            return False
        return _initialize_team_on_repo(repo, gh_token, log=log)


def _initialize_team_on_repo(
    repo: str,
    gh_token: str,
    *,
    log: Callable[[str], None] = print,
) -> bool:
    """Clone ``repo`` (``owner/name``) to a temp dir and run the scaffold installer.

    Idempotent: the installer no-ops when the workflow is already on the default
    branch or a setup branch already exists. Best-effort — returns ``True`` if
    the installer was run (whether or not it had to change anything), ``False``
    if it could not be attempted. Never raises.
    """
    if "/" not in repo:
        log(f"[team-init] expected owner/repo, got {repo!r}; skipping.")
        return False
    if not gh_token:
        log("[team-init] no GH token available; skipping team setup.")
        return False
    if not _INSTALL_SCRIPT.exists():
        log(f"[team-init] installer not found at {_INSTALL_SCRIPT}; skipping.")
        return False

    repo_name = repo.split("/", 1)[1]
    auth_url = clone_url(repo, gh_token)
    tmp = tempfile.mkdtemp(prefix="sciencehands-team-init-")
    clone_dir = os.path.join(tmp, repo_name)
    try:
        clone = subprocess.run(
            ["git", "clone", "--quiet", auth_url, clone_dir],
            capture_output=True,
            text=True,
        )
        if clone.returncode != 0:
            log(f"[team-init] clone failed: {clone.stderr.strip()}")
            return False

        env = dict(os.environ)
        # The token under the names gh reads, plus GH_HOST and the enterprise
        # token names when this deployment is not on github.com.
        env.update(gh_cli_env(gh_token))
        env["SCIENCEHANDS_TEAM_REPO_DIR"] = clone_dir
        proc = subprocess.run(
            ["bash", str(_INSTALL_SCRIPT), repo_name],
            cwd=clone_dir,
            env=env,
            capture_output=True,
            text=True,
        )
        for line in ((proc.stdout or "") + (proc.stderr or "")).splitlines():
            log(f"[team-init] {line}")
        return True
    except Exception as e:  # noqa: BLE001 - best-effort, never fatal
        log(f"[team-init] team setup skipped (error: {e})")
        return False
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
