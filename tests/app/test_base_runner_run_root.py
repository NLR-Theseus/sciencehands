from __future__ import annotations

import argparse
import json
import sys

import pytest

from sciencehands.app import base_runner
from sciencehands import cli, paths, settings
from sciencehands.app import app, reset_repo, session_manager


def test_runner_default_workspace_uses_configured_run_root(monkeypatch, tmp_path):
    monkeypatch.setenv("SCIENCEHANDS_RUN_ROOT", str(tmp_path / "custom-runs"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    workspace = base_runner._default_workspace_dir("coadvisor", "owner/repo")

    assert workspace == str(tmp_path / "custom-runs" / "sh_coadvisor_owner__repo")


@pytest.mark.parametrize("root_value", ["~/runs", "$HOME/runs"])
def test_runtime_paths_follow_run_root_at_call_time(monkeypatch, tmp_path, root_value):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SCIENCEHANDS_RUN_ROOT", root_value)
    monkeypatch.delenv("SCIENCEHANDS_SESSION_REGISTRY", raising=False)
    monkeypatch.delenv("STATE_PATH", raising=False)
    root = tmp_path / "runs"
    assert paths.run_root() == root
    assert session_manager.run_root() == root
    assert session_manager.SessionRegistry().path == root / "sessions.json"
    assert reset_repo._registry_path("owner/repo") == root / "repos" / "owner__repo" / "sessions.json"
    assert paths.daemon_state_path() == root / "daemon-state.json"
    assert paths.daemon_state_path(repo="owner/repo") == root / "repos" / "owner__repo" / "daemon-state.json"
    assert paths.session_registry_path(repo="owner/repo") == root / "repos" / "owner__repo" / "sessions.json"
    monkeypatch.setenv("SCIENCEHANDS_RUN_ROOT", str(tmp_path / "other"))
    assert session_manager.SessionRegistry().path == tmp_path / "other" / "sessions.json"


def test_settings_leave_the_per_repo_paths_to_the_daemon(isolated_settings_files, tmp_path):
    # Their default depends on the repo. A default resolved here would be exported
    # by launch_env and read by the daemon as an override, pinning one shared file.
    root = tmp_path / "custom-runs"
    settings.user_env_file().write_text(f"SCIENCEHANDS_RUN_ROOT={root}\n")
    resolution = settings.resolve(environ={})
    assert resolution.get("SCIENCEHANDS_SESSION_REGISTRY") == ""
    assert resolution.get("STATE_PATH") == ""
    env = settings.launch_env(resolution, environ={})
    assert "SCIENCEHANDS_SESSION_REGISTRY" not in env
    assert "STATE_PATH" not in env


def test_explicit_metadata_paths_override_run_root(monkeypatch, tmp_path):
    monkeypatch.setenv("SCIENCEHANDS_RUN_ROOT", str(tmp_path / "runs"))
    monkeypatch.setenv("SCIENCEHANDS_SESSION_REGISTRY", str(tmp_path / "registry.json"))
    monkeypatch.setenv("STATE_PATH", str(tmp_path / "poller.json"))
    assert paths.session_registry_path() == tmp_path / "registry.json"
    assert paths.daemon_state_path() == tmp_path / "poller.json"
    resolution = settings.resolve()
    assert resolution.get("SCIENCEHANDS_SESSION_REGISTRY") == str(tmp_path / "registry.json")
    assert resolution.get("STATE_PATH") == str(tmp_path / "poller.json")


def test_metadata_writers_create_missing_run_root(monkeypatch, tmp_path):
    root = tmp_path / "new" / "runs"
    monkeypatch.setenv("SCIENCEHANDS_RUN_ROOT", str(root))
    monkeypatch.delenv("SCIENCEHANDS_SESSION_REGISTRY", raising=False)
    registry = session_manager.SessionRegistry()
    registry.save()
    state_path = paths.daemon_state_path(environ={"SCIENCEHANDS_RUN_ROOT": str(root)})
    app.save_state(state_path, app.load_state(state_path))
    assert (root / "sessions.json").is_file()
    assert state_path.is_file()


def test_control_cli_reads_registry_under_run_root(monkeypatch, tmp_path):
    root = tmp_path / "runs"
    root.mkdir()
    monkeypatch.setenv("SCIENCEHANDS_RUN_ROOT", str(root))
    monkeypatch.delenv("SCIENCEHANDS_SESSION_REGISTRY", raising=False)
    session = {"repo": "owner/repo", "session_id": "sh_coadvisor_owner__repo_0"}
    (root / "sessions.json").write_text(json.dumps({"sessions": {"one": session}}))
    assert cli._sessions_for("owner/repo") == [session]


def test_legacy_metadata_is_not_loaded_implicitly(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("SCIENCEHANDS_RUN_ROOT", raising=False)
    monkeypatch.delenv("SCIENCEHANDS_SESSION_REGISTRY", raising=False)
    monkeypatch.delenv("STATE_PATH", raising=False)
    (tmp_path / ".sciencehands_sessions.json").write_text("invalid legacy registry")
    (tmp_path / ".sciencehands_daemon_state.json").write_text("invalid legacy state")
    assert session_manager.SessionRegistry().sessions == {}
    assert app.load_state(paths.daemon_state_path())["team_discussion_number"] is None


@pytest.mark.parametrize("overrides", [[], ["--state", "/explicit/state.json",
                                         "--session-registry", "/explicit/sessions.json"]])
def test_daemon_argument_defaults_and_explicit_overrides(monkeypatch, tmp_path, overrides):
    root = tmp_path / "runs"
    monkeypatch.setenv("SCIENCEHANDS_RUN_ROOT", str(root))
    monkeypatch.delenv("SCIENCEHANDS_SESSION_REGISTRY", raising=False)
    monkeypatch.delenv("STATE_PATH", raising=False)
    monkeypatch.setattr(sys, "argv", ["sciencehands", "--repo", "owner/repo", *overrides])
    parse_args = argparse.ArgumentParser.parse_args
    captured = {}

    class Parsed(Exception):
        pass

    def capture(parser):
        captured.update(vars(parse_args(parser)))
        raise Parsed

    monkeypatch.setattr(argparse.ArgumentParser, "parse_args", capture)
    with pytest.raises(Parsed):
        app.main()
    # Without overrides the defaults are worked out per repo after --repo is known.
    assert captured["state"] == ("/explicit/state.json" if overrides else None)
    assert captured["session_registry"] == ("/explicit/sessions.json" if overrides else None)
