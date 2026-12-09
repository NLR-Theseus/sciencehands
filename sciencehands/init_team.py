"""Prepare checkout submodules and the selected team during interactive init."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Callable, Dict, Optional

from sciencehands import health, paths
from sciencehands.setup_wizard import Prompter

UPDATE_TIMEOUT_S = 1800
INSTALL_TIMEOUT_S = 300


def prepare(
    env: Dict[str, str],
    p: Prompter,
    *,
    root: Optional[Path] = None,
    run: Callable = subprocess.run,
) -> bool:
    root = root if root is not None else paths.repo_root()
    p.say("\n=== Team setup ===")
    statuses = {
        path: health.submodule_status(root, name, path, run=run)
        for name, path in health.SUBMODULES
    }
    for status in statuses.values():
        p.say(status.result.line())
    if root is None or all(s.result.status == health.SKIPPED for s in statuses.values()):
        p.say("  [-] skipped: team installation requires a Git checkout")
        return True

    failed = any(s.result.status == health.ERROR for s in statuses.values())
    blocked = [path for path, s in statuses.items() if s.missing and s.changed]
    if blocked:
        p.say(
            "  [!] warning: not updating submodules with differing checked-out commits: "
            + ", ".join(blocked)
        )
    missing = [path for path, s in statuses.items() if s.missing and not s.changed]
    if missing and p.yes("Initialize missing submodules recursively?", True):
        p.say("  Initializing submodules; this may take a while...")
        try:
            update = run(
                ["git", "-C", str(root), "submodule", "update", "--init", "--recursive", "--", *missing],
                capture_output=True, text=True, timeout=UPDATE_TIMEOUT_S,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            p.say(f"  [x] error:   submodule initialization failed: {e}")
            failed = True
        else:
            if update.returncode:
                detail = (update.stderr or update.stdout or "").strip() or f"exit {update.returncode}"
                p.say(f"  [x] error:   submodule initialization failed: {detail}")
                failed = True
            else:
                p.say("  [+] ok:      missing submodules initialized")

    contrib_name, contrib_path = health.SUBMODULES[1]
    contrib = health.submodule_status(root, contrib_name, contrib_path, run=run)
    if contrib.missing or contrib.result.status in (health.ERROR, health.SKIPPED):
        p.say("  [x] error:   team installation requires an initialized contrib submodule")
        return False

    team = env.get("SCIENCEHANDS_TEAM") or "SH_DEFAULT_TEAM_1"
    package_root = root / "sciencehands"
    active_path = package_root / "_active_team.json"
    if active_path.is_file():
        try:
            active = json.loads(active_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            p.say(f"  [x] error:   cannot read installed team metadata: {e}")
            return False
        if not isinstance(active, dict):
            p.say("  [x] error:   invalid installed team metadata")
            return False
        if active.get("variation_id") == team:
            p.say(f"  [+] ok:      team {team} is already installed")
            return not failed
        p.say(
            f"  Replacing the managed team overlay with {team}; "
            "changes to managed files will be replaced."
        )

    installer = root / contrib_path / "scripts" / "unpack_sciencehands.py"
    try:
        installed = run(
            [sys.executable, str(installer), "--variation", team, "--sciencehands-root", str(package_root)],
            capture_output=True, text=True, timeout=INSTALL_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        p.say(f"  [x] error:   team {team} installation failed: {e}")
        return False
    if installed.returncode:
        detail = (installed.stderr or installed.stdout or "").strip() or f"exit {installed.returncode}"
        p.say(f"  [x] error:   team {team} installation failed: {detail}")
        return False
    p.say(f"  [+] ok:      installed team {team}")
    return not failed
