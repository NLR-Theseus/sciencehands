"""Paths must survive `uv pip install`, not just a git checkout.

Everything used to hang off `Path(__file__).parent.parent[.parent]`, which walks up
to the repo root. That works in a clone *by coincidence*: the repo has the
`sciencehands` package beside a sibling `thes_mcp`, the same shape setuptools puts
in `site-packages`. So package data resolves either way and the paths that are NOT
package data resolve into `site-packages/` and are simply absent.

The in-process tests below pin the three roots. The install test at the bottom is
the only one that can actually catch a regression of the original bug, because in a
checkout the wrong answer and the right answer are the same string.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from sciencehands import paths, settings as st

REPO = Path(__file__).resolve().parent.parent


# ---- the three roots -------------------------------------------------------


def test_package_root_holds_the_files_that_ship_in_the_wheel():
    for relative in (
        "agents/config/coadvisor/default.yaml",
        "agents/prompts",
        "team/scaffold/install.sh",
    ):
        assert (paths.PACKAGE_ROOT / relative).exists(), relative


def test_thes_mcp_root_is_the_installed_package():
    assert (paths.THES_MCP_ROOT / "__init__.py").exists()


def test_home_prefers_the_explicit_env_var(tmp_path, monkeypatch):
    monkeypatch.setenv(paths.HOME_ENV, str(tmp_path))

    assert paths.sciencehands_home() == tmp_path.resolve()


def test_home_falls_back_to_the_checkout_in_a_clone(monkeypatch):
    """A developer running from a clone must see no change at all."""
    monkeypatch.delenv(paths.HOME_ENV, raising=False)

    assert paths.sciencehands_home() == REPO


def test_home_is_read_at_call_time_not_cached_at_import(tmp_path, monkeypatch):
    """`init` can write files mid-run, and tests redirect it."""
    monkeypatch.setenv(paths.HOME_ENV, str(tmp_path))
    first = paths.sciencehands_home()
    other = tmp_path / "second"
    other.mkdir()
    monkeypatch.setenv(paths.HOME_ENV, str(other))

    assert paths.sciencehands_home() != first


def test_deployment_files_follow_home(tmp_path, monkeypatch):
    """The conftest fixture stubs these for isolation, so load a fresh copy of settings."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("_real_settings", Path(st.__file__))
    assert spec and spec.loader
    real = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "_real_settings", real)
    spec.loader.exec_module(real)
    monkeypatch.setenv(paths.HOME_ENV, str(tmp_path))

    assert real.secrets_env_file() == tmp_path.resolve() / "secrets.env"
    assert real.litellm_config_path() == tmp_path.resolve() / "litellm" / "config.yaml"


def test_repo_root_requires_a_pyproject_beside_the_package():
    """`site-packages` also has a `sciencehands` dir; only a checkout has both."""
    assert paths.repo_root() == REPO
    assert (REPO / "pyproject.toml").is_file()


# ---- the one that would have caught the original bug -----------------------


@pytest.mark.integration
@pytest.mark.skipif(shutil.which("uv") is None, reason="needs uv to build a wheel")
def test_paths_resolve_from_a_site_packages_only_install(tmp_path):
    """Install into a scratch venv, then resolve paths from OUTSIDE the repo.

    Run from inside the checkout this proves nothing: Python would import the local
    package and every path would look right. `cwd=tmp_path` is the whole test.
    """
    venv = tmp_path / "venv"
    subprocess.run(["uv", "venv", str(venv)], check=True, capture_output=True)
    python = venv / "bin" / "python"
    subprocess.run(
        ["uv", "pip", "install", "--python", str(python), "--no-deps", str(REPO)],
        check=True, capture_output=True, text=True,
    )

    home = tmp_path / "deployment"
    home.mkdir()
    (home / "secrets.env").write_text("GH_TOKEN=x\n")
    (home / "litellm").mkdir()
    (home / "litellm" / "config.yaml").write_text("model_list: []\n")

    probe = """
import json
from sciencehands import paths, settings as st
from sciencehands.app import team_setup as ts
print(json.dumps({
    "secrets": st.secrets_env_file().exists(),
    "litellm": st.litellm_config_path().exists(),
    "install_sh": ts._INSTALL_SCRIPT.exists(),
    "role_config": (paths.PACKAGE_ROOT / "agents/config/coadvisor/default.yaml").exists(),
    "prompts": (paths.PACKAGE_ROOT / "agents/prompts").is_dir(),
    "repo_root_is_none": paths.repo_root() is None,
    "home": str(paths.sciencehands_home()),
}))
"""
    env = {**os.environ, paths.HOME_ENV: str(home)}
    env.pop("PYTHONPATH", None)  # or the checkout would shadow site-packages
    proc = subprocess.run(
        [str(python), "-c", probe],
        cwd=tmp_path, env=env, capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr
    import json

    got = json.loads(proc.stdout.strip().splitlines()[-1])

    assert got["secrets"], "secrets.env must follow SCIENCEHANDS_HOME, not site-packages"
    assert got["litellm"], "litellm config must follow SCIENCEHANDS_HOME"
    assert got["install_sh"], (
        "team/scaffold ships in the wheel; the old __file__ arithmetic looked for "
        "it one directory too high, in site-packages/sciencehands/team/"
    )
    assert got["role_config"] and got["prompts"], "package data must resolve"
    assert got["repo_root_is_none"], (
        "a site-packages install is not a checkout; the overlay probe must say so"
    )
    assert got["home"] == str(home.resolve())
