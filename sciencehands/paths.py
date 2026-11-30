"""Where ScienceHands' files are: separate roots for separate kinds of data.

Everything used to hang off ``Path(__file__).parent.parent[.parent]``, which walks
up to the git repo root. That works in a checkout *by coincidence*: the repo
happens to contain the ``sciencehands`` package next to a sibling ``thes_mcp``,
which is the same shape setuptools produces in ``site-packages``. So package data
resolves either way, and the paths that are **not** package data —
``secrets.env``, ``.superfacility``, ``litellm/config.yaml`` — silently resolve
into ``site-packages/`` under ``uv pip install`` and are simply not there.

The fix is to stop pretending one path answers three questions:

``PACKAGE_ROOT`` / ``THES_MCP_ROOT``
    Files that ship inside the wheel: agent config, prompts, skills, the team
    scaffold, MCP server modules. Resolved with ``importlib.resources`` so a
    wheel, an editable install and a checkout all agree.

``SCIENCEHANDS_HOME``
    Per-deployment files that belong to whoever is *running* ScienceHands, not to
    the installed package: ``secrets.env``, ``.superfacility``, the LiteLLM
    config, the separately-provisioned ODR venv. These cannot be derived from
    ``__file__`` at all — in a pip install there is no correct answer, only a
    location the operator chooses.

``repo_root()``
    The checkout itself, or None. Only for things that are *about* being in a
    checkout — the developer overlay and the team auto-install — which should
    answer "no" cleanly under a pip install rather than be redirected somewhere.

``SCIENCEHANDS_RUN_ROOT``
    Runtime session workspaces and, unless explicitly overridden, the session
    registry and daemon poller state. Resolved at call time without loading legacy
    home-directory metadata.
"""

from __future__ import annotations

import os
import re
from importlib.resources import files
from pathlib import Path
from typing import Mapping, Optional

#: Overrides where per-deployment files are looked for. Declared as a Setting in
#: ``settings.py`` too, so it appears in ``sciencehands config show`` with its source.
HOME_ENV = "SCIENCEHANDS_HOME"
DEFAULT_RUN_ROOT = "~/.sciencehands_runs"


def run_root(environ: Optional[Mapping[str, str]] = None) -> Path:
    env = os.environ if environ is None else environ
    value = env.get("SCIENCEHANDS_RUN_ROOT") or DEFAULT_RUN_ROOT
    return Path(os.path.expanduser(os.path.expandvars(value)))


def repo_run_dir(
    repo: str, root: Optional[Path] = None, environ: Optional[Mapping[str, str]] = None
) -> Path:
    """``<run root>/repos/<owner>__<repo>``: the daemon's per-repo files.

    The session registry and the poller state used to be one file each for the
    whole run root, so a daemon started on one repo loaded, reported on and
    acted on another repo's sessions and cached state.
    """
    env = os.environ if environ is None else environ
    base = root if root is not None else run_root(env)
    return base / "repos" / repo.replace("/", "__")


def session_registry_path(
    root: Optional[Path] = None,
    environ: Optional[Mapping[str, str]] = None,
    repo: Optional[str] = None,
) -> Path:
    """The session registry: ``repo``'s own file, or the old shared one without it.

    ``SCIENCEHANDS_SESSION_REGISTRY`` wins either way. The shared
    ``<run root>/sessions.json`` is read only to migrate it and by viewers that
    show every repo.
    """
    env = os.environ if environ is None else environ
    override = env.get("SCIENCEHANDS_SESSION_REGISTRY")
    if override:
        return Path(os.path.expanduser(os.path.expandvars(override)))
    if repo:
        return repo_run_dir(repo, root, env) / "sessions.json"
    return (root if root is not None else run_root(env)) / "sessions.json"


def session_registry_for_reading(
    repo: str, root: Optional[Path] = None, environ: Optional[Mapping[str, str]] = None
) -> Path:
    """The registry that currently holds ``repo``'s sessions.

    Its own file once a daemon has run on it since the move to per-repo files,
    the old shared file until then. For read-only tools such as ``status`` and
    ``reset-repo``, which must not depend on a daemon having migrated first.
    """
    own = session_registry_path(root, environ, repo=repo)
    if own.exists():
        return own
    shared = session_registry_path(root, environ)
    return shared if shared.exists() else own


def session_registry_paths(
    root: Optional[Path] = None, environ: Optional[Mapping[str, str]] = None
) -> list:
    """Every registry under the run root: the old shared one, then each repo's."""
    env = os.environ if environ is None else environ
    override = env.get("SCIENCEHANDS_SESSION_REGISTRY")
    if override:
        return [Path(os.path.expanduser(os.path.expandvars(override)))]
    base = root if root is not None else run_root(env)
    found = [base / "sessions.json"] if (base / "sessions.json").exists() else []
    return found + sorted((base / "repos").glob("*/sessions.json"))


def daemon_state_path(
    environ: Optional[Mapping[str, str]] = None,
    repo: Optional[str] = None,
    role: Optional[str] = None,
) -> Path:
    """The poller state for a repo and role, or the old shared file without a repo.

    ``STATE_PATH`` wins either way. The shared file is never migrated: it has no
    record of which repo it belongs to, so a repo's first start on its own file
    begins fresh (primed from now).
    """
    env = os.environ if environ is None else environ
    override = env.get("STATE_PATH")
    if override:
        return Path(os.path.expanduser(os.path.expandvars(override)))
    if repo:
        if role and not re.fullmatch(r"[a-zA-Z0-9_-]+", role):
            raise ValueError(f"Invalid daemon role: {role!r}")
        filename = f"daemon-state-{role}.json" if role and role != "coadvisor" else "daemon-state.json"
        return repo_run_dir(repo, environ=env) / filename
    return run_root(env) / "daemon-state.json"


def _resource_root(package: str) -> Path:
    """The installed location of ``package``, however it was installed.

    Falls back to ``__file__`` arithmetic only if the importlib lookup cannot
    produce a real filesystem path (a zipimported or namespace package), which
    this project is not — but a wrong answer here would be a confusing crash
    deep in a runner, so it degrades instead of raising.
    """
    try:
        return Path(str(files(package))).resolve()
    except (ModuleNotFoundError, TypeError, ValueError):
        return (Path(__file__).resolve().parent.parent / package).resolve()


#: The installed ``sciencehands`` package: agent config, prompts, skills, team scaffold.
PACKAGE_ROOT = _resource_root("sciencehands")
#: The installed ``thes_mcp`` package: MCP server modules.
THES_MCP_ROOT = _resource_root("thes_mcp")


def repo_root() -> Optional[Path]:
    """The git checkout this package lives in, or None when pip-installed.

    A checkout has the package directory *and* a ``pyproject.toml`` beside it.
    In ``site-packages`` the first is true and the second is not, which is
    exactly the distinction the old arithmetic could not make.
    """
    candidate = PACKAGE_ROOT.parent
    if (candidate / "pyproject.toml").is_file() and (candidate / "sciencehands").is_dir():
        return candidate
    return None


def sciencehands_home() -> Path:
    """Where this deployment's own files live.

    ``SCIENCEHANDS_HOME`` wins. Otherwise the checkout root, so a developer
    running from a clone sees no change at all. Otherwise the working directory,
    which is where someone who pip-installed ScienceHands into their own project
    runs the daemon from.

    Read at call time, never cached at import: tests redirect it, and the daemon
    resolves settings before and after ``init`` may have written new files.
    """
    override = os.environ.get(HOME_ENV)
    if override:
        return Path(override).expanduser().resolve()
    repo = repo_root()
    return repo if repo is not None else Path.cwd().resolve()
