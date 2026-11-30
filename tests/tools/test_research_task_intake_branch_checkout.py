from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from omegaconf import OmegaConf

from sciencehands.tools import research_tools as gr


ISSUE_NUMBER = "277"
BRANCH_NAME = "sciencehands/issue-277-existing-task"
QUESTION = "How does existing branch checkout preserve config?"


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _commit_all(repo: Path, message: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)


def _create_repo_with_research_branch(
    tmp_path: Path, branch_source: str, identity: str | None
) -> tuple[Path, Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "ScienceHands Test")
    _git(repo, "config", "user.email", "sciencehands-test@example.com")
    (repo / "README.md").write_text("main branch\n")
    _commit_all(repo, "initial main commit")

    _git(repo, "checkout", "-b", BRANCH_NAME)
    issue_root = repo / ".sciencehands"
    if identity:
        issue_root /= identity
    research_dir = issue_root / f"issue_{ISSUE_NUMBER}"
    research_dir.mkdir(parents=True)
    (research_dir / "config.yaml").write_text(
        "existing_config: preserve me\n"
        "project:\n"
        "  root: /old/container/repo\n"
        f"  branch: {BRANCH_NAME}\n"
    )
    (research_dir / "plan.md").write_text("existing plan\n")
    (research_dir / "AGENTS.md").write_text("existing agent memory\n")
    role_memory = issue_root / "memory.md"
    if identity:
        role_memory.write_text("existing role memory\n")
    _commit_all(repo, "initialize existing research branch")

    _git(repo, "checkout", "-b", "sciencehands/issue-277-wrong-branch")
    (research_dir / "config.yaml").write_text(
        "existing_config: wrong branch\n"
        "project:\n"
        "  root: /wrong/branch/repo\n"
        "  branch: sciencehands/issue-277-wrong-branch\n"
    )
    _commit_all(repo, "add branch-specific config decoy")

    if branch_source == "remote":
        remote = tmp_path / "remote.git"
        subprocess.run(["git", "init", "--bare", str(remote)], check=True)
        _git(repo, "remote", "add", "origin", str(remote))
        _git(repo, "push", "-u", "origin", "main")
        _git(repo, "push", "origin", BRANCH_NAME)
        _git(repo, "checkout", "main")
        _git(repo, "branch", "-D", "sciencehands/issue-277-wrong-branch")
        _git(repo, "branch", "-D", BRANCH_NAME)
    else:
        _git(repo, "checkout", "main")

    return repo, research_dir, role_memory


@pytest.fixture
def intake_config(monkeypatch, tmp_path):
    repo = tmp_path / "project"
    repo.mkdir()
    monkeypatch.setenv("PROJECT_ROOT", str(repo))
    monkeypatch.delenv("SELECTED_REPO_NAME", raising=False)
    monkeypatch.delenv("SCIENCEHANDS_IDENTITY", raising=False)
    monkeypatch.setattr(gr.config, "_config", None)
    monkeypatch.setattr(gr.config, "_config_path", None)
    gr.config._initialize()
    gr.config.initialize_from_context(repo="owner/repo")
    monkeypatch.setattr(gr, "dedupe_slug", lambda *args: "existing-task")
    return repo


@pytest.mark.parametrize("branch_source", ["local", "remote"])
@pytest.mark.parametrize("identity", [None, "coadvisor"])
def test_task_intake_checks_out_existing_branch_before_config_write(
    monkeypatch, tmp_path, intake_config, branch_source, identity
) -> None:
    repo, research_dir, role_memory = _create_repo_with_research_branch(
        tmp_path, branch_source, identity
    )
    monkeypatch.setenv("PROJECT_ROOT", str(repo))
    gr.config.set("project.root", str(repo))
    if identity:
        monkeypatch.setenv("SCIENCEHANDS_IDENTITY", identity)

    result = gr.task_intake_handler(
        {
            "research_question_or_task": QUESTION,
            "issue_url": f"https://github.com/owner/repo/issues/{ISSUE_NUMBER}",
            "branch_name": BRANCH_NAME,
        }
    )

    assert result["success"] is True
    assert _git(repo, "branch", "--show-current") == BRANCH_NAME
    assert (research_dir / "config.yaml").read_text().startswith("repo:")
    assert (research_dir / "plan.md").read_text() == "existing plan\n"
    assert (research_dir / "AGENTS.md").read_text() == "existing agent memory\n"
    if identity:
        assert role_memory.read_text() == "existing role memory\n"
    config_data = OmegaConf.load(research_dir / "config.yaml")
    assert config_data.existing_config == "preserve me"
    assert config_data.repo.issue_number == ISSUE_NUMBER
    assert config_data.project.root == str(repo)
    assert config_data.project.branch == BRANCH_NAME

    gr.config._initialize(issue_number=int(ISSUE_NUMBER))
    assert gr.config.get("project.root") == str(repo)
    assert gr.config.get("project.branch") == BRANCH_NAME
    assert gr.config.get("repo.issue_number") == ISSUE_NUMBER
    assert gr.config._config_path == research_dir / "config.yaml"


@pytest.mark.parametrize("identity", [None, "coadvisor"])
def test_config_reload_does_not_read_same_issue_from_sibling_repo(
    monkeypatch, tmp_path, identity
) -> None:
    repo = tmp_path / "current-repo"
    sibling = repo / "sibling-repo"
    repo.mkdir()
    sibling.mkdir()
    issue_root = sibling / ".sciencehands"
    if identity:
        issue_root /= identity
    sibling_config = issue_root / f"issue_{ISSUE_NUMBER}" / "config.yaml"
    sibling_config.parent.mkdir(parents=True)
    sibling_config.write_text("repo:\n  full: wrong/sibling\n")

    monkeypatch.setenv("PROJECT_ROOT", str(repo))
    monkeypatch.setenv("SELECTED_REPO_NAME", sibling.name)
    if identity:
        monkeypatch.setenv("SCIENCEHANDS_IDENTITY", identity)
    else:
        monkeypatch.delenv("SCIENCEHANDS_IDENTITY", raising=False)
    gr.config._initialize(issue_number=int(ISSUE_NUMBER))

    assert gr.config._config_path is None
    assert gr.config.get("repo.full") is None

    gr.config.update({"repo.issue_number": ISSUE_NUMBER})

    assert (
        repo
        / gr.sciencehands_base_segment()
        / f"issue_{ISSUE_NUMBER}"
        / "config.yaml"
    ).is_file()
    assert sibling_config.read_text() == "repo:\n  full: wrong/sibling\n"


def test_failed_checkout_does_not_create_issue_config_or_discard_local_evidence(
    monkeypatch, tmp_path, intake_config
) -> None:
    repo = intake_config
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "ScienceHands Test")
    _git(repo, "config", "user.email", "sciencehands-test@example.com")
    (repo / "README.md").write_text("main branch\n")
    _commit_all(repo, "initial main commit")

    research_dir = repo / ".sciencehands" / f"issue_{ISSUE_NUMBER}"
    research_dir.mkdir(parents=True)
    evidence = research_dir / "config.yaml"
    evidence.write_text("local evidence\n")
    _git(repo, "checkout", "-b", BRANCH_NAME)
    evidence.write_text("tracked target config\n")
    _commit_all(repo, "track issue config on target branch")
    _git(repo, "checkout", "main")
    research_dir.mkdir(parents=True)
    evidence.write_text("local evidence\n")

    result = gr.task_intake_handler(
        {
            "research_question_or_task": QUESTION,
            "issue_url": f"https://github.com/owner/repo/issues/{ISSUE_NUMBER}",
            "branch_name": BRANCH_NAME,
        }
    )

    assert result["success"] is False
    assert _git(repo, "branch", "--show-current") == "main"
    assert evidence.read_text() == "local evidence\n"
    assert not (research_dir / "plan.md").exists()
    assert not (research_dir / "AGENTS.md").exists()
    assert gr.config.get("repo.issue_number") is None
