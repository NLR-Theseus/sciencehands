"""install.sh end to end against a local bare origin: no GitHub, no gh."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

SCAFFOLD = Path(__file__).parents[2] / "sciencehands" / "team" / "scaffold"
INSTALL = SCAFFOLD / "install.sh"
# One coadvisor row is enough for render_team_md.py to produce TEAM.md offline.
ROSTER = [{
    "id": "ScienceHands-Coadvisor",
    "personType": "AI",
    "advisorIds": [],
    "github_id": "",
    "plan": {"githubBranch": "", "githubIssues": ""},
}]
WORKFLOW_REL = ".github/workflows/render_team.yaml"
BRANCH = "sciencehands/team-setup"


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout


@pytest.fixture()
def origin(tmp_path: Path) -> Path:
    """A bare origin whose main holds a README and a team.json (so the installer
    never calls GitHub to generate one)."""
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "--quiet", "-b", "main", str(bare)], check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "--quiet", str(bare), str(seed)], check=True, capture_output=True)
    (seed / "README.md").write_text("# test\n")
    (seed / "team.json").write_text(json.dumps(ROSTER) + "\n")
    _git("add", "README.md", "team.json", cwd=seed)
    _git("commit", "-q", "-m", "init", cwd=seed)
    _git("push", "-q", "origin", "HEAD:main", cwd=seed)
    return bare


def _run_install(tmp_path: Path, origin: Path, **extra_env: str) -> subprocess.CompletedProcess:
    repo = tmp_path / "clone"
    subprocess.run(["git", "clone", "--quiet", str(origin), str(repo)], check=True, capture_output=True)
    # A `gh` that always fails keeps the installer off the network.
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    gh = stub_bin / "gh"
    gh.write_text("#!/bin/sh\nexit 1\n")
    gh.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN", "SCIENCEHANDS_TEAM_RUNS_ON")}
    env["PATH"] = os.pathsep.join([str(stub_bin), str(Path(sys.executable).parent), env.get("PATH", "")])
    env["SCIENCEHANDS_TEAM_REPO_DIR"] = str(repo)
    env.update(extra_env)
    return subprocess.run(
        ["bash", str(INSTALL), repo.name], cwd=repo, env=env, capture_output=True, text=True,
    )


def _pushed_workflow(origin: Path) -> str:
    return _git("show", f"{BRANCH}:{WORKFLOW_REL}", cwd=origin)


def test_installer_pushes_the_shipped_workflow_unchanged_by_default(tmp_path: Path, origin: Path) -> None:
    proc = _run_install(tmp_path, origin)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "[team-setup] done." in proc.stdout
    assert _pushed_workflow(origin) == (SCAFFOLD / "workflows" / "render_team.yaml").read_text()
    for script in ("render_team_md.py", "sync_team_discussion.py", "sync_issue_assignments.py"):
        assert _git("show", f"{BRANCH}:scripts/{script}", cwd=origin)


def test_installer_leaves_runs_on_alone_for_the_default_label(tmp_path: Path, origin: Path) -> None:
    proc = _run_install(tmp_path, origin, SCIENCEHANDS_TEAM_RUNS_ON="ubuntu-latest")

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "    runs-on: ubuntu-latest\n" in _pushed_workflow(origin)
    assert "workflow runs-on" not in proc.stdout


@pytest.mark.parametrize("label", ["theseus-runners", "[self-hosted, linux, x64]"])
def test_installer_writes_the_configured_runs_on_label(tmp_path: Path, origin: Path, label: str) -> None:
    proc = _run_install(tmp_path, origin, SCIENCEHANDS_TEAM_RUNS_ON=label)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert f"[team-setup] workflow runs-on: {label}" in proc.stdout
    workflow = _pushed_workflow(origin)
    assert f"    runs-on: {label}\n" in workflow
    assert "ubuntu-latest" not in workflow
    assert yaml.safe_load(workflow)["jobs"]["render-team"]["runs-on"] == yaml.safe_load(label)




def test_a_good_push_says_one_line(tmp_path: Path, origin: Path) -> None:
    # The installer opens the setup PR itself, so git's progress and GitHub's
    # "Create a pull request ... by visiting" hint would only repeat it.
    result = _run_install(tmp_path, origin)
    assert f"[team-setup] pushed {BRANCH}." in result.stdout
    assert "new branch" not in result.stdout + result.stderr


def test_a_failed_push_shows_gits_output(tmp_path: Path, origin: Path) -> None:
    hook = origin / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho 'refusing this push' >&2\nexit 1\n")
    hook.chmod(0o755)
    result = _run_install(tmp_path, origin)
    assert "refusing this push" in result.stdout
    assert "[team-setup] push failed" in result.stdout
    assert f"[team-setup] pushed {BRANCH}." not in result.stdout
