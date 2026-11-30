from __future__ import annotations

from pathlib import Path

import sciencehands.tools.team_management as team_management


def test_list_available_roles_ignores_role_configs(monkeypatch, tmp_path: Path) -> None:
    config_dir = tmp_path / "agents" / "config" / "cosolver"
    config_dir.mkdir(parents=True)
    (config_dir / "default.yaml").write_text("role: cosolver\n", encoding="utf-8")
    (config_dir / "cfd.yaml").write_text("role: cosolver\n", encoding="utf-8")
    (config_dir / "hpc_agent.yaml").write_text(
        "identity_class: hpc_agent\ndescription: HPC specialist\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(team_management, "_repo_dir", lambda: None)
    monkeypatch.setattr("importlib.resources.files", lambda _package: tmp_path)

    result = team_management.list_available_roles({})
    classes = [entry["identity_class"] for entry in result["recruitable_identity_classes"]]

    assert "hpc_agent" in classes, classes
    assert "cfd" not in classes, classes
    assert "cosolver" not in classes, classes


