from pathlib import Path

from sciencehands.app.base_runner import (
    CONTAINER_DEVELOPER_OVERLAY_ROOT,
    CONTAINER_MCP_OVERLAY_ROOT,
    CONTAINER_PACKAGE_ROOT,
    _developer_overlay_resources,
)


def test_developer_overlay_activates_only_at_repository_root(tmp_path: Path) -> None:
    repo_root = tmp_path / "sciencehands-repo"
    package_root = repo_root / "sciencehands"
    (package_root / "agents" / "prompts").mkdir(parents=True)
    (package_root / "skills").mkdir()

    resource_root, volumes = _developer_overlay_resources(
        cwd=repo_root,
        repo_root=repo_root,
    )

    assert resource_root == CONTAINER_DEVELOPER_OVERLAY_ROOT
    assert volumes == [f"{package_root}:{CONTAINER_DEVELOPER_OVERLAY_ROOT}:ro"]


def test_developer_overlay_also_mounts_the_checkouts_mcp_servers(tmp_path: Path) -> None:
    # Team installs put MCP servers (e.g. HPC) in thes_mcp/ beside sciencehands/,
    # outside the package mount, so it needs its own.
    repo_root = tmp_path / "sciencehands-repo"
    package_root = repo_root / "sciencehands"
    (package_root / "agents" / "prompts").mkdir(parents=True)
    (repo_root / "thes_mcp" / "third_party" / "hpc").mkdir(parents=True)

    resource_root, volumes = _developer_overlay_resources(
        cwd=repo_root,
        repo_root=repo_root,
    )

    assert resource_root == CONTAINER_DEVELOPER_OVERLAY_ROOT
    assert volumes == [
        f"{package_root}:{CONTAINER_DEVELOPER_OVERLAY_ROOT}:ro",
        f"{repo_root / 'thes_mcp'}:{CONTAINER_MCP_OVERLAY_ROOT}:ro",
    ]


def test_developer_overlay_is_disabled_outside_repository_root(tmp_path: Path) -> None:
    repo_root = tmp_path / "sciencehands-repo"
    package_root = repo_root / "sciencehands"
    (package_root / "agents" / "prompts").mkdir(parents=True)
    (package_root / "skills").mkdir()

    resource_root, volumes = _developer_overlay_resources(
        cwd=repo_root / "workspace",
        repo_root=repo_root,
    )

    assert resource_root == CONTAINER_PACKAGE_ROOT
    assert volumes == []


def test_developer_overlay_falls_back_when_source_tree_is_incomplete(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "sciencehands-repo"
    (repo_root / "sciencehands").mkdir(parents=True)

    resource_root, volumes = _developer_overlay_resources(
        cwd=repo_root,
        repo_root=repo_root,
    )

    assert resource_root == CONTAINER_PACKAGE_ROOT
    assert volumes == []