"""Each repo has its own session registry and poller state.

They used to be one file each for the whole run root, so a daemon started on one
repo loaded, reported on and acted on another repo's sessions and cached state
(transcript cleanup ran ``gh`` against the other repo, ``--clear-sessions``
stopped its containers, a cached team-discussion number leaked across).
"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext

import pytest

from sciencehands import cli, paths
from sciencehands.app import reset_repo
from sciencehands.app import app
from sciencehands.app.data_models import AgentRole, AgentSession, SessionStatus
from sciencehands.app.session_manager import SessionRegistry, migrate_shared_registry
from sciencehands.viewer import event_reader


@pytest.fixture
def root(monkeypatch, tmp_path):
    root = tmp_path / "runs"
    monkeypatch.setenv("SCIENCEHANDS_RUN_ROOT", str(root))
    monkeypatch.delenv("SCIENCEHANDS_SESSION_REGISTRY", raising=False)
    monkeypatch.delenv("STATE_PATH", raising=False)
    return root


def _row(repo: str, sid: str, status: str = "running") -> dict:
    return {"repo": repo, "session_id": sid, "status": status}


def _write(path, rows: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"sessions": rows}))


def _rows(path) -> dict:
    return json.loads(path.read_text())["sessions"]


def test_each_repo_gets_its_own_files(root):
    assert paths.session_registry_path(repo="a/x") == root / "repos" / "a__x" / "sessions.json"
    assert paths.daemon_state_path(repo="a/x") == root / "repos" / "a__x" / "daemon-state.json"
    assert paths.session_registry_path(repo="a/x") != paths.session_registry_path(repo="b/y")


def test_poller_state_is_independent_for_each_repo_and_role(root):
    identities = [
        ("a/x", "coadvisor"),
        ("a/x", "simulated_research_advisor"),
        ("b/y", "coadvisor"),
    ]
    state_paths = [paths.daemon_state_path(repo=repo, role=role) for repo, role in identities]
    assert len(set(state_paths)) == len(identities)
    assert state_paths[0] == paths.daemon_state_path(repo="a/x")
    for index, state_path in enumerate(state_paths):
        state = app.load_state(state_path)
        state["watermarks"]["issues_created_after"] = f"watermark-{index}"
        state["seen"]["issue_ids"] = [index]
        app.save_state(state_path, state)
    for index, state_path in enumerate(state_paths):
        state = app.load_state(state_path)
        assert state["watermarks"]["issues_created_after"] == f"watermark-{index}"
        assert state["seen"]["issue_ids"] == [index]


@pytest.mark.parametrize(("repo", "role"), [
    ("a/x", "coadvisor"),
    ("a/x", "simulated_research_advisor"),
    ("b/y", "coadvisor"),
])
def test_daemon_start_uses_repo_role_path(root, monkeypatch, repo, role):
    class StateReached(Exception):
        pass

    def capture_state(path):
        assert path == paths.daemon_state_path(repo=repo, role=role)
        raise StateReached

    monkeypatch.setattr("sys.argv", ["sciencehands", "--repo", repo, "--agent-role", role])
    monkeypatch.setattr(app, "_maybe_auto_install_team", lambda **kwargs: None)
    monkeypatch.setattr(app, "setup_github_auth", lambda repo: ("token", None))
    monkeypatch.setattr(app, "load_state", capture_state)
    monkeypatch.setattr(app.file_state, "lock", lambda *args, **kwargs: nullcontext())
    with pytest.raises(StateReached):
        app.main()


def test_shared_registry_writers_preserve_both_roles(root):
    path = paths.session_registry_path(repo="a/x")
    coadvisor, advisor = SessionRegistry(path), SessionRegistry(path)
    sessions = [
        AgentSession(session_id="co", repo="a/x", role=AgentRole.COADVISOR),
        AgentSession(session_id="advisor", repo="a/x", role=AgentRole.SIMULATED_RESEARCH_ADVISOR),
    ]
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda pair: pair[0].register(pair[1]), zip((coadvisor, advisor), sessions)))
    assert set(SessionRegistry(path).sessions) == {"co", "advisor"}


def test_stale_registry_cannot_delete_a_concurrently_updated_session(root):
    path = paths.session_registry_path(repo="a/x")
    first = SessionRegistry(path)
    first.register(AgentSession(session_id="co", repo="a/x", role=AgentRole.COADVISOR))
    second = SessionRegistry(path)
    second.sessions["co"].status = SessionStatus.PAUSED
    second.save()
    with pytest.raises(RuntimeError, match="changed concurrently"):
        first.remove("co")
    assert SessionRegistry(path).sessions["co"].status is SessionStatus.PAUSED


def test_concurrent_session_creation_does_not_overwrite_a_different_row(root):
    path = paths.session_registry_path(repo="a/x")
    first, second = SessionRegistry(path), SessionRegistry(path)
    first.register(AgentSession(session_id="same", repo="a/x", role=AgentRole.COADVISOR))
    with pytest.raises(RuntimeError, match="created concurrently"):
        second.register(AgentSession(
            session_id="same", repo="a/x", role=AgentRole.SIMULATED_RESEARCH_ADVISOR,
        ))
    assert SessionRegistry(path).sessions["same"].role is AgentRole.COADVISOR


def test_reconcile_tmux_does_not_modify_other_roles(root, monkeypatch):
    path = paths.session_registry_path(repo="a/x")
    registry = SessionRegistry(path)
    registry.register(AgentSession(session_id="co", repo="a/x", role=AgentRole.COADVISOR))
    registry.register(AgentSession(
        session_id="advisor", repo="a/x", role=AgentRole.SIMULATED_RESEARCH_ADVISOR,
    ))
    registry.register(AgentSession(session_id="other", repo="b/y", role=AgentRole.COADVISOR))
    monkeypatch.setattr("sciencehands.app.session_manager.tmux_session_exists", lambda name: False)
    registry.reconcile_tmux(owner_role=AgentRole.COADVISOR, repo="a/x")
    assert registry.sessions["co"].status is SessionStatus.CRASHED
    assert registry.sessions["advisor"].status is SessionStatus.STARTING
    assert registry.sessions["other"].status is SessionStatus.STARTING


def test_concurrent_migration_preserves_both_repos(root):
    shared = paths.session_registry_path()
    _write(shared, {"s1": _row("a/x", "s1"), "s2": _row("b/y", "s2")})
    repos = ("a/x", "b/y")
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(
            lambda repo: migrate_shared_registry(repo, paths.session_registry_path(repo=repo), shared),
            repos,
        )) == [1, 1]
    assert set(_rows(paths.session_registry_path(repo="a/x"))) == {"s1"}
    assert set(_rows(paths.session_registry_path(repo="b/y"))) == {"s2"}


def test_explicit_paths_still_win_over_the_per_repo_default(root, monkeypatch, tmp_path):
    monkeypatch.setenv("SCIENCEHANDS_SESSION_REGISTRY", str(tmp_path / "reg.json"))
    monkeypatch.setenv("STATE_PATH", str(tmp_path / "state.json"))
    assert paths.session_registry_path(repo="a/x") == tmp_path / "reg.json"
    assert paths.daemon_state_path(repo="a/x") == tmp_path / "state.json"


def test_migration_moves_only_this_repos_rows_and_keeps_the_rest(root):
    shared = paths.session_registry_path()
    _write(shared, {"s1": _row("a/x", "s1"), "s2": _row("b/y", "s2", "crashed")})
    dest = paths.session_registry_path(repo="a/x")

    assert migrate_shared_registry("a/x", dest, shared) == 1

    assert _rows(dest) == {"s1": _row("a/x", "s1")}
    assert _rows(shared) == {"s2": _row("b/y", "s2", "crashed")}


def test_migration_removes_the_shared_file_once_it_is_empty(root):
    shared = paths.session_registry_path()
    _write(shared, {"s1": _row("a/x", "s1")})
    dest = paths.session_registry_path(repo="a/x")
    assert migrate_shared_registry("a/x", dest, shared) == 1
    assert not shared.exists()


def test_migration_runs_once_and_never_overwrites_a_repo_file(root):
    shared = paths.session_registry_path()
    dest = paths.session_registry_path(repo="a/x")
    _write(dest, {"new": _row("a/x", "new")})
    _write(shared, {"old": _row("a/x", "old")})
    assert migrate_shared_registry("a/x", dest, shared) == 0
    assert _rows(dest) == {"new": _row("a/x", "new")}
    assert _rows(shared) == {"old": _row("a/x", "old")}


@pytest.mark.parametrize("content", [None, json.dumps({"sessions": {}})])
def test_migration_with_nothing_to_move_does_nothing(root, content):
    shared = paths.session_registry_path()
    if content is not None:
        shared.parent.mkdir(parents=True, exist_ok=True)
        shared.write_text(content)
    dest = paths.session_registry_path(repo="a/x")
    assert migrate_shared_registry("a/x", dest, shared) == 0
    assert not dest.exists()


def test_invalid_shared_registry_is_reported(root):
    shared = paths.session_registry_path()
    shared.parent.mkdir(parents=True)
    shared.write_text("not json")
    with pytest.raises(RuntimeError, match="Cannot migrate session registry"):
        migrate_shared_registry("a/x", paths.session_registry_path(repo="a/x"), shared)


def test_status_and_reset_read_the_repos_own_file_once_it_exists(root):
    _write(paths.session_registry_path(), {"old": _row("a/x", "old")})
    # Before this repo's daemon has migrated: the shared file still holds its rows.
    assert [s["session_id"] for s in cli._sessions_for("a/x")] == ["old"]
    assert reset_repo._registry_path("a/x") == paths.session_registry_path()

    _write(paths.session_registry_path(repo="a/x"), {"new": _row("a/x", "new")})
    assert [s["session_id"] for s in cli._sessions_for("a/x")] == ["new"]
    assert reset_repo._registry_path("a/x") == paths.session_registry_path(repo="a/x")


def test_the_viewer_merges_every_repos_registry(root):
    _write(paths.session_registry_path(), {"sh_coadvisor_old__r_0": _row("old/r", "sh_coadvisor_old__r_0")})
    _write(paths.session_registry_path(repo="a/x"), {"sh_coadvisor_a__x_0": _row("a/x", "sh_coadvisor_a__x_0")})
    _write(paths.session_registry_path(repo="b/y"), {"sh_coadvisor_b__y_0": _row("b/y", "sh_coadvisor_b__y_0")})
    for sid in ("sh_coadvisor_old__r_0", "sh_coadvisor_a__x_0", "sh_coadvisor_b__y_0"):
        (root / sid / "agent_conversations" / "c1" / "events").mkdir(parents=True)

    found = {s.session_id: s.repo for s in event_reader.discover_sessions(root)}

    assert found == {
        "sh_coadvisor_old__r_0": "old/r",
        "sh_coadvisor_a__x_0": "a/x",
        "sh_coadvisor_b__y_0": "b/y",
    }
