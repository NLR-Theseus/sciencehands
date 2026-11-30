from __future__ import annotations

import ast
import json
import shutil
from pathlib import Path

from sciencehands.app import app, base_runner


def _load_entrypoint_function(name: str):
    source_path = Path(__file__).resolve().parents[2] / "sciencehands" / "agent_server_entry.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == name
    )
    namespace = {
        "ACTIVE_TEAM_FILENAME": "_active_team.json",
        "CONTAINER_DEVELOPER_OVERLAY_ROOT": Path("/workspace/sciencehands_overlay"),
        "Path": Path,
        "json": json,
    }
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(source_path), "exec"), namespace)
    return namespace[name]


def _write_manifest(package_root: Path, **values: object) -> None:
    package_root.mkdir(parents=True, exist_ok=True)
    (package_root / "_active_team.json").write_text(json.dumps(values), encoding="utf-8")


def _assert_default_team_overlay_files(package_root: Path) -> None:
    config_dir = package_root / "agents" / "config" / "cosolver"
    prompt_dir = package_root / "agents" / "prompts" / "cosolver" / "identity_classes"
    identities = [
        "data_analysis_agent",
        "literature_agent",
        "computational_scientist_agent",
        "plan_verifier_agent",
        "reviewer_agent",
    ]

    assert (config_dir / "default_team.yaml").is_file()
    for identity in identities:
        assert (config_dir / f"{identity}.yaml").is_file()
        assert (prompt_dir / f"{identity}.aa.j2").is_file()

    assert (package_root / "skills" / "exploratory-data-analysis" / "SKILL.md").is_file()
    assert (package_root / "skills" / "plan_verifier" / "SKILL.md").is_file()
    assert (package_root / ".." / "thes_mcp" / "third_party" / "hpc" / "mcp_server.py").is_file()
    assert (package_root / ".sciencehands-awesome-contrib.json").is_file()


def test_host_role_config_resolver_reads_matching_manifest(tmp_path: Path, monkeypatch) -> None:
    package_root = tmp_path / "sciencehands"
    _write_manifest(package_root, role="cosolver", role_config="cfd.yaml")
    monkeypatch.setattr(base_runner.paths, "PACKAGE_ROOT", tmp_path / "sciencehands")

    assert base_runner._resolve_role_config_filename("cosolver") == "cfd.yaml"
    assert base_runner._resolve_role_config_filename("coadvisor") == "default.yaml"


def test_host_role_config_resolver_falls_back_for_invalid_manifest(tmp_path: Path, monkeypatch) -> None:
    package_root = tmp_path / "sciencehands"
    package_root.mkdir(parents=True)
    (package_root / "_active_team.json").write_text("{invalid", encoding="utf-8")
    monkeypatch.setattr(base_runner.paths, "PACKAGE_ROOT", tmp_path / "sciencehands")

    assert base_runner._resolve_role_config_filename("cosolver") == "default.yaml"


def test_container_package_root_prefers_developer_overlay(tmp_path: Path) -> None:
    image_pkg = tmp_path / "image" / "sciencehands"
    overlay_pkg = tmp_path / "overlay" / "sciencehands"
    (image_pkg / "agents" / "config" / "cosolver").mkdir(parents=True)
    (overlay_pkg / "agents" / "config" / "cosolver").mkdir(parents=True)

    selected = _load_entrypoint_function("_select_package_root")(
        image_pkg,
        overlay_pkg,
    )

    assert selected == overlay_pkg


def test_container_package_root_falls_back_to_generic_image(tmp_path: Path) -> None:
    image_pkg = tmp_path / "image" / "sciencehands"
    overlay_pkg = tmp_path / "overlay" / "sciencehands"
    (image_pkg / "agents" / "config" / "cosolver").mkdir(parents=True)

    selected = _load_entrypoint_function("_select_package_root")(
        image_pkg,
        overlay_pkg,
    )

    assert selected == image_pkg


def test_container_role_config_resolver_reads_developer_overlay_manifest(tmp_path: Path) -> None:
    _write_manifest(tmp_path, role="cosolver", role_config="default_team.yaml")

    assert _load_entrypoint_function("_resolve_cosolver_role_config")(tmp_path) == "default_team.yaml"


def test_container_role_config_resolver_falls_back_for_non_cosolver(tmp_path: Path) -> None:
    _write_manifest(tmp_path, role="coadvisor", role_config="coadvisor.yaml")

    assert _load_entrypoint_function("_resolve_cosolver_role_config")(tmp_path) == "default.yaml"


def test_auto_install_materializes_requested_variation(tmp_path: Path, monkeypatch) -> None:
    source_root = tmp_path / "checkout"
    package_root = source_root / "sciencehands"
    (package_root / "agents" / "config" / "cosolver").mkdir(parents=True)
    (package_root / "agents" / "prompts" / "cosolver").mkdir(parents=True)
    default_config = package_root / "agents" / "config" / "cosolver" / "default.yaml"
    default_source = Path(__file__).resolve().parents[2] / "sciencehands" / "agents" / "config" / "cosolver" / "default.yaml"
    shutil.copy2(default_source, default_config)
    worker_source = default_source.parents[2] / "prompts" / "cosolver" / "default_worker.aa.j2"
    shutil.copy2(worker_source, package_root / "agents" / "prompts" / "cosolver")
    contrib_source = Path(__file__).resolve().parents[2] / "third_party" / "sciencehands-awesome-contrib"
    contrib_target = source_root / "third_party" / "sciencehands-awesome-contrib"
    shutil.copytree(contrib_source, contrib_target, ignore=shutil.ignore_patterns(".git", ".venv"))
    monkeypatch.setenv("SCIENCEHANDS_TEAM", "SH_DEFAULT_TEAM_0")

    app._maybe_auto_install_team(cwd=source_root, repo_root=source_root)

    manifest = json.loads((package_root / "_active_team.json").read_text(encoding="utf-8"))
    assert manifest["variation_id"] == "SH_DEFAULT_TEAM_0", "Variation ID should match the requested team"
    assert manifest["role_config"] == "default_team.yaml", "Role config should match the default team config"
    assert manifest["installed_identities"] == [
        "data_analysis_agent",
        "literature_agent",
        "computational_scientist_agent",
        "reviewer_agent",
        "plan_verifier_agent",
    ], f"Installed identities should match the default team overlay: {manifest['installed_identities']}"
    _assert_default_team_overlay_files(package_root)


def test_auto_install_uses_repo_root_even_when_cwd_is_session_dir(tmp_path: Path, monkeypatch) -> None:
    source_root = tmp_path / "checkout"
    package_root = source_root / "sciencehands"
    (package_root / "agents" / "config" / "cosolver").mkdir(parents=True)
    (package_root / "agents" / "prompts" / "cosolver").mkdir(parents=True)
    default_config = package_root / "agents" / "config" / "cosolver" / "default.yaml"
    default_source = Path(__file__).resolve().parents[2] / "sciencehands" / "agents" / "config" / "cosolver" / "default.yaml"
    shutil.copy2(default_source, default_config)
    worker_source = default_source.parents[2] / "prompts" / "cosolver" / "default_worker.aa.j2"
    shutil.copy2(worker_source, package_root / "agents" / "prompts" / "cosolver")
    contrib_source = Path(__file__).resolve().parents[2] / "third_party" / "sciencehands-awesome-contrib"
    contrib_target = source_root / "third_party" / "sciencehands-awesome-contrib"
    shutil.copytree(contrib_source, contrib_target, ignore=shutil.ignore_patterns(".git", ".venv"))
    session_dir = tmp_path / ".sciencehands_runs" / "session-123"
    session_dir.mkdir(parents=True)
    monkeypatch.chdir(session_dir)
    monkeypatch.setenv("SCIENCEHANDS_TEAM", "SH_DEFAULT_TEAM_0")

    app._maybe_auto_install_team(cwd=session_dir, repo_root=source_root)

    manifest = json.loads((package_root / "_active_team.json").read_text(encoding="utf-8"))
    assert manifest["variation_id"] == "SH_DEFAULT_TEAM_0"
    assert manifest["role_config"] == "default_team.yaml"
    _assert_default_team_overlay_files(package_root)


def test_auto_install_skips_matching_variation(tmp_path: Path, monkeypatch) -> None:
    source_root = tmp_path / "checkout"
    package_root = source_root / "sciencehands"
    _write_manifest(package_root, variation_id="SH_DEFAULT_TEAM_0")
    monkeypatch.setenv("SCIENCEHANDS_TEAM", "SH_DEFAULT_TEAM_0")

    app._maybe_auto_install_team(cwd=source_root, repo_root=source_root)

    assert list(package_root.iterdir()) == [package_root / "_active_team.json"]