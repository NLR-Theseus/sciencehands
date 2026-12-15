from sciencehands.app import control
from sciencehands.app.data_models import AgentRole
from sciencehands.app.base_runner import _controlled_workspace


def test_docker_workspace_creation_and_lifetime_do_not_hold_lifecycle_lock(
    tmp_path, monkeypatch
):
    monkeypatch.setenv(control.CONTROL_DIR_ENV, str(tmp_path / "control"))
    monkeypatch.setenv("SCIENCEHANDS_RUN_ROOT", str(tmp_path / "runs"))
    repo = "owner/repo"
    workspace_dir = tmp_path / "runs" / "session"
    workspace_dir.mkdir(parents=True)

    class FakeDockerWorkspace:
        def __init__(self, **_kwargs):
            with control.lifecycle_lock(repo, blocking=False):
                pass
            self._container_id = "container-id"

        def __enter__(self):
            with control.lifecycle_lock(repo, blocking=False):
                pass
            return self

        def __exit__(self, *_args):
            return None

    monkeypatch.setattr("sciencehands.app.loopback_workspace.LoopbackDockerWorkspace", FakeDockerWorkspace)

    with _controlled_workspace(repo, None, str(workspace_dir), server_image="test") as workspace:
        assert workspace._container_id == "container-id"
        with control.lifecycle_lock(repo, blocking=False):
            pass

    assert (workspace_dir / "container.id").read_text() == "container-id"


def test_poll_cycle_reconciles_tmux_under_lifecycle_lock_after_refresh(monkeypatch):
    import threading
    from types import SimpleNamespace

    import pytest

    from sciencehands.app import app

    class ReachedPollReconcile(BaseException):
        pass

    repo = "o/r"
    events = []

    def lock_is_free():
        free = []

        def probe():
            try:
                with control.lifecycle_lock(repo, blocking=False):
                    free.append(True)
            except RuntimeError:
                free.append(False)

        thread = threading.Thread(target=probe)
        thread.start()
        thread.join()
        return free[0]

    def reconcile_tmux(**_kwargs):
        events.append(("reconcile_tmux", lock_is_free()))
        if sum(event[0] == "reconcile_tmux" for event in events) == 2:
            raise ReachedPollReconcile()
        return []

    monkeypatch.setattr("sys.argv", ["sciencehands", "--repo", repo, "--backfill", "--dry-run"])
    monkeypatch.setattr(app, "_maybe_auto_install_team", lambda **kwargs: None)
    monkeypatch.setattr(app, "setup_github_auth", lambda repo: ("token", None))
    monkeypatch.setattr(app, "load_role_config", lambda *args: ({}, "test.yaml"))
    monkeypatch.setattr(app, "require_max_cosolvers", lambda *args: 1)
    monkeypatch.setattr(app, "load_max_swe_agents", lambda *args: 0)
    monkeypatch.setattr(app, "load_transcripts_enabled", lambda *args: False)
    monkeypatch.setattr(app, "load_heartbeat_config", lambda *args: SimpleNamespace())
    monkeypatch.setattr(app, "team_management_enabled_for_run", lambda *args: False)
    monkeypatch.setattr(app, "SessionRegistry", lambda **kwargs: SimpleNamespace(
        sessions={}, path="sessions.json",
        reconcile_tmux=reconcile_tmux, refresh=lambda: events.append(("refresh",)),
    ))
    monkeypatch.setattr(app, "SessionManager", lambda **kwargs: SimpleNamespace(
        main_role=AgentRole.COADVISOR, get_session_status_report=lambda: "",
    ))
    monkeypatch.setattr(app, "GitHubClient", lambda **kwargs: object())
    monkeypatch.setattr(app, "get_self_login", lambda gh: "bot")
    monkeypatch.setattr(
        app, "reconcile_run_control",
        lambda **kwargs: (control.ControlState(repo=repo), []),
    )

    with pytest.raises(ReachedPollReconcile):
        app.main()
    poll_events = events[events.index(("reconcile_tmux", False)) + 1:]
    assert poll_events[-2:] == [("refresh",), ("reconcile_tmux", False)]


def test_github_token_refresh_failure_does_not_skip_local_hard_stop(monkeypatch):
    import pytest
    from types import SimpleNamespace

    from sciencehands.app import app

    class ExitPollLoop(BaseException):
        pass

    class ExpiringToken:
        calls = 0

        def current(self):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("injected token refresh failure")
            raise ExitPollLoop()

    token_mgr = ExpiringToken()
    reconciliations = []
    repo = "o/r"

    def reconcile(**kwargs):
        reconciliations.append(kwargs)
        return control.ControlState(repo=repo), []

    monkeypatch.setattr(
        "sys.argv", ["sciencehands", "--repo", repo, "--backfill", "--dry-run"]
    )
    monkeypatch.setattr(app, "_maybe_auto_install_team", lambda **kwargs: None)
    monkeypatch.setattr(
        app, "setup_github_auth", lambda _repo: ("token", token_mgr)
    )
    monkeypatch.setattr(app, "load_role_config", lambda *args: ({}, "test.yaml"))
    monkeypatch.setattr(app, "require_max_cosolvers", lambda *args: 1)
    monkeypatch.setattr(app, "load_max_swe_agents", lambda *args: 0)
    monkeypatch.setattr(app, "load_transcripts_enabled", lambda *args: False)
    monkeypatch.setattr(app, "load_heartbeat_config", lambda *args: SimpleNamespace())
    monkeypatch.setattr(app, "team_management_enabled_for_run", lambda *args: False)
    monkeypatch.setattr(
        app, "SessionRegistry",
        lambda **_kwargs: SimpleNamespace(
            sessions={}, path="sessions.json",
            reconcile_tmux=lambda **_kw: [], refresh=lambda: None,
        ),
    )
    monkeypatch.setattr(
        app, "SessionManager",
        lambda **_kwargs: SimpleNamespace(
            main_role=AgentRole.COADVISOR, get_session_status_report=lambda: "",
        ),
    )
    monkeypatch.setattr(app, "GitHubClient", lambda **_kwargs: object())
    monkeypatch.setattr(app, "get_self_login", lambda _gh: "bot")
    monkeypatch.setattr(
        app, "reconcile_run_control",
        reconcile,
    )
    monkeypatch.setattr(app, "_sleep_watching_control", lambda *_args: None)

    with pytest.raises(ExitPollLoop):
        app.main()

    assert reconciliations
    assert reconciliations[0]["allow_restarts"] is False
