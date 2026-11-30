from __future__ import annotations

import json
import subprocess
import sys
import fcntl
import os
import shutil
import signal
import time
import pytest
from pathlib import Path
from types import SimpleNamespace

from sciencehands.app.data_models import AgentRole, AgentSession, SessionStatus, Trigger
from sciencehands.app.session_manager import SessionManager, SessionRegistry
import sciencehands.app.session_manager as sm


def _make_session(session_id: str = "sh_coadvisor_owner__repo_0") -> AgentSession:
    return AgentSession(
        session_id=session_id,
        role=AgentRole.COADVISOR,
        repo="owner/repo",
        tmux_session_name=session_id,
        status=SessionStatus.RUNNING,
    )


def _make_trigger() -> Trigger:
    return Trigger(
        kind="mention_comment",
        url="https://github.com/owner/repo/issues/1",
        title="Issue #1",
        body="@sciencehands hi",
        actor="alice",
        key="k1",
        repo="owner/repo",
        number=1,
    )


def test_registry_writers_preserve_other_sessions_and_field_updates(tmp_path):
    path = tmp_path / "sessions.json"
    first = SessionRegistry(path)
    second = SessionRegistry(path)
    one = _make_session("one")
    first.register(one)
    second.register(_make_session("two"))
    assert set(SessionRegistry(path).sessions) == {"one", "two"}

    second.sessions["one"].status = SessionStatus.PAUSED
    second.sessions["one"].updated_at = "2030-01-02T00:00:00+00:00"
    second.save()
    one.banked_tokens["prompt_tokens"] = 7
    one.updated_at = "2030-01-01T00:00:00+00:00"
    first.save()
    saved = SessionRegistry(path).sessions["one"]
    assert saved.status is SessionStatus.PAUSED
    assert saved.banked_tokens["prompt_tokens"] == 7
    assert saved.updated_at == "2030-01-02T00:00:00+00:00"


def test_registry_refresh_does_not_log_session_count_per_read(tmp_path, capsys):
    registry = SessionRegistry(tmp_path / "sessions.json")
    registry.register(_make_session("one"))
    capsys.readouterr()

    registry.refresh()

    assert "loaded 1 sessions" not in capsys.readouterr().out


def test_runner_cannot_replace_another_process_lock(tmp_path):
    path = tmp_path / "runner.lock"
    with path.open("w") as handle:
        handle.write("owner\n")
        handle.flush()
        inode = path.stat().st_ino
        fcntl.flock(handle, fcntl.LOCK_EX)
        result = subprocess.run(
            [sys.executable, "-c",
             "import sys; from sciencehands.app.runner_lock import hold; hold(sys.argv[1])",
             str(tmp_path)],
            capture_output=True, text=True, timeout=10,
        )
        assert result.returncode != 0
        assert path.stat().st_ino == inode
        assert path.read_text() == "owner\n"


def test_held_launch_does_not_create_or_mutate_a_session(tmp_path, monkeypatch):
    from sciencehands.app import control

    monkeypatch.setenv("SCIENCEHANDS_RUN_ROOT", str(tmp_path / "runs"))
    monkeypatch.setenv("SCIENCEHANDS_CONTROL_DIR", str(tmp_path / "control"))
    control.set_mode("owner/repo", control.RunMode.PAUSED)
    manager = SessionManager("coadvisor", registry=SessionRegistry(tmp_path / "sessions.json"), max_cosolvers=2)
    monkeypatch.setattr(sm, "session_is_live", lambda session: pytest.fail("held launch observed resources"))
    with pytest.raises(sm.SessionHeld):
        manager.start_session(_make_session(), "runner.py")
    assert not manager.registry.sessions
    assert not (tmp_path / "runs").exists()


def test_launch_refuses_live_runner_without_replacing_its_lock(tmp_path, monkeypatch):
    monkeypatch.setenv("SCIENCEHANDS_RUN_ROOT", str(tmp_path / "runs"))
    monkeypatch.setenv("SCIENCEHANDS_CONTROL_DIR", str(tmp_path / "control"))
    session = _make_session()
    workspace = tmp_path / "runs" / session.session_id
    workspace.mkdir(parents=True)
    lock_path = workspace / "runner.lock"
    manager = SessionManager("coadvisor", registry=SessionRegistry(tmp_path / "sessions.json"), max_cosolvers=2)
    with lock_path.open("w") as handle:
        handle.write("existing owner")
        handle.flush()
        inode = lock_path.stat().st_ino
        fcntl.flock(handle, fcntl.LOCK_EX)
        with pytest.raises(RuntimeError, match="live resources"):
            manager.start_session(session, "runner.py")
        assert lock_path.stat().st_ino == inode
        assert lock_path.read_text() == "existing owner"
    assert not (workspace / "launch.sh").exists()


def test_replacement_waiting_for_lifecycle_ownership_is_not_crashed(tmp_path, monkeypatch):
    from sciencehands.app import control

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SCIENCEHANDS_HOME", str(tmp_path))
    monkeypatch.setenv("SCIENCEHANDS_RUN_ROOT", str(tmp_path / "runs"))
    monkeypatch.setenv("SCIENCEHANDS_CONTROL_DIR", str(tmp_path / "control"))
    monkeypatch.setattr(sm, "running_agent_containers", lambda: {})
    monkeypatch.setattr(sm, "tmux_session_exists", lambda name: True)
    monkeypatch.setattr(sm, "tmux_kill_session", lambda name: None)
    session = _make_session()
    workspace = tmp_path / "runs" / session.session_id
    workspace.mkdir(parents=True)
    lock = workspace / "runner.lock"
    lock.write_text("previous owner\n")
    inode = lock.stat().st_ino
    (workspace / "runner.exit").write_text("previous exit\n")
    ready, claimed, finish = (tmp_path / name for name in ("ready", "claimed", "finish"))
    script = tmp_path / "runner.py"
    script.write_text(
        "import sys, time\nfrom pathlib import Path\n"
        f"sys.path.insert(0, {str(Path(sm.__file__).parents[2])!r})\n"
        "from sciencehands.app import control, runner_lock\n"
        f"Path({str(ready)!r}).touch()\n"
        f"with control.lifecycle_lock({session.repo!r}):\n"
        f"    runner_lock.hold({str(workspace)!r})\n"
        f"    Path({str(claimed)!r}).touch()\n"
        f"while not Path({str(finish)!r}).exists(): time.sleep(0.01)\n"
    )
    processes = []
    def launch(**kwargs):
        processes.append(subprocess.Popen(
            kwargs["command"], shell=True, start_new_session=True,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        ))
    monkeypatch.setattr(sm, "tmux_create_session", launch)
    manager = SessionManager("coadvisor", registry=SessionRegistry(tmp_path / "sessions.json"), max_cosolvers=2)
    def wait_for(condition):
        deadline = time.monotonic() + 10
        while not condition() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert condition(), "launcher/runner did not reach the expected lifecycle boundary"
    try:
        with control.lifecycle_lock(session.repo):
            manager.start_session(session, f"{sys.executable} {script}")
            wait_for(ready.exists)
            assert manager.registry.reconcile_tmux() == []
            assert session.status is SessionStatus.STARTING
            assert lock.stat().st_ino == inode
            assert not (workspace / "runner.exit").exists()
        wait_for(claimed.exists)
        assert manager.registry.reconcile_tmux() == []
        assert session.status is SessionStatus.RUNNING
        assert lock.stat().st_ino == inode
        finish.touch()
        wait_for(lambda: (workspace / "runner.exit").exists() and (workspace / "runner.exit").read_text().strip() == "0")
        assert manager.registry.reconcile_tmux() == [session]
        assert session.status is SessionStatus.CRASHED
    finally:
        for process in processes:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            process.communicate(timeout=10)


def test_tmux_session_exists_true_on_zero_exit(monkeypatch):
    def _ok(*args, **kwargs):
        return SimpleNamespace()

    monkeypatch.setattr(sm.subprocess, "run", _ok)
    assert sm.tmux_session_exists("sess") is True


def test_tmux_session_exists_false_on_nonzero_exit(monkeypatch):
    def _fail(*args, **kwargs):
        raise subprocess.CalledProcessError(returncode=1, cmd=args[0], stderr=b"can't find session: sess")

    monkeypatch.setattr(sm.subprocess, "run", _fail)
    assert sm.tmux_session_exists("sess") is False


def test_tmux_observation_error_is_not_absence(monkeypatch):
    def fail(*args, **kwargs):
        raise subprocess.CalledProcessError(1, args[0], stderr=b"Permission denied")
    monkeypatch.setattr(sm.subprocess, "run", fail)
    with pytest.raises(RuntimeError, match="Permission denied"):
        sm.tmux_session_exists("sess")


def test_tmux_create_session_invokes_expected_command(monkeypatch):
    seen = {}

    def _capture(cmd, **kwargs):
        seen["cmd"] = cmd
        seen["kwargs"] = kwargs
        return SimpleNamespace()

    monkeypatch.setattr(sm.subprocess, "run", _capture)
    sm.tmux_create_session("sess", "python runner.py", "/tmp/wd")
    assert seen["cmd"] == [sm.TMUX_BIN, "new-session", "-d", "-s", "sess", "-c", "/tmp/wd", "python runner.py"]
    assert seen["kwargs"]["check"] is True
    assert seen["kwargs"]["capture_output"] is True


def test_tmux_send_keys_quotes_payload_and_invokes_expected_command(monkeypatch):
    seen = {}

    def _capture(cmd, **kwargs):
        seen["cmd"] = cmd
        seen["kwargs"] = kwargs
        return SimpleNamespace()

    monkeypatch.setattr(sm.subprocess, "run", _capture)
    sm.tmux_send_keys("sess", "hello world")
    assert seen["cmd"] == [sm.TMUX_BIN, "send-keys", "-t", "=sess:", "hello world", "Enter"]
    assert seen["kwargs"]["check"] is True
    assert seen["kwargs"]["capture_output"] is True


def test_empty_tmux_name_never_reaches_tmux(monkeypatch):
    # `-t ""` means "the current or most recent session" to tmux, so a session
    # record with no tmux name once killed a live coadvisor from the test suite.
    monkeypatch.setattr(
        sm.subprocess, "run", lambda *a, **k: pytest.fail(f"tmux was called: {a}")
    )
    assert sm.tmux_session_exists("") is False
    sm.tmux_kill_session("")
    with pytest.raises(ValueError):
        sm.tmux_send_keys("", "hello")


@pytest.mark.skipif(shutil.which("tmux") is None, reason="needs tmux")
def test_tmux_targets_match_one_session_exactly():
    # Runs against the suite's private tmux server (see tests/conftest.py).
    # The anchor keeps that server up: killing its last session shuts it down,
    # and a has-session racing the shutdown fails with "server exited
    # unexpectedly" (seen on Linux CI) instead of reporting the session gone.
    sm.tmux_create_session("sh_exact_anchor", "sleep 60")
    sm.tmux_create_session("sh_exact_10", "sleep 60")
    try:
        assert sm.tmux_session_exists("sh_exact_10") is True
        assert sm.tmux_session_exists("sh_exact_1") is False  # not a prefix match
        assert sm.tmux_session_exists("") is False
        sm.tmux_kill_session("sh_exact_1")
        sm.tmux_kill_session("")
        assert sm.tmux_session_exists("sh_exact_10") is True
        sm.tmux_send_keys("sh_exact_10", "true")
        sm.tmux_kill_session("sh_exact_10")
        assert sm.tmux_session_exists("sh_exact_10") is False
    finally:
        sm.tmux_kill_session("sh_exact_10")
        sm.tmux_kill_session("sh_exact_anchor")


def test_reconcile_tmux_marks_crashed_when_registry_alive_but_tmux_missing(
    tmp_path: Path, monkeypatch
):
    registry = SessionRegistry(path=tmp_path / "sessions.json")
    s = _make_session()
    registry.register(s)

    monkeypatch.setattr(sm, "tmux_session_exists", lambda name: False)
    registry.reconcile_tmux()
    assert s.status == SessionStatus.CRASHED


def test_reconcile_tmux_detects_runner_reported_crash_with_live_pane(
    tmp_path: Path, monkeypatch
):
    registry = SessionRegistry(path=tmp_path / "sessions.json")
    s = _make_session("sh_coadvisor_owner__repo_runner_crashed")
    ws = tmp_path / "ws"
    ws.mkdir()
    s.workspace_dir = str(ws)
    (ws / "status.json").write_text(json.dumps({"status": "crashed"}))
    registry.register(s)

    pane_checks: list[str] = []
    monkeypatch.setattr(
        sm,
        "tmux_session_exists",
        lambda name: pane_checks.append(name) or True,
    )

    assert registry.reconcile_tmux() == [s]
    assert s.status == SessionStatus.CRASHED
    assert registry.reconcile_tmux() == []
    assert pane_checks == []

    on_disk = json.loads((tmp_path / "sessions.json").read_text())
    assert on_disk["sessions"][s.session_id]["status"] == "crashed"


def test_reconcile_tmux_uses_liveness_when_runner_status_is_malformed(
    tmp_path: Path, monkeypatch
):
    registry = SessionRegistry(path=tmp_path / "sessions.json")
    s = _make_session("sh_coadvisor_owner__repo_bad_status")
    ws = tmp_path / "ws"
    ws.mkdir()
    s.workspace_dir = str(ws)
    (ws / "status.json").write_text("not json")
    registry.register(s)

    monkeypatch.setattr(sm, "tmux_session_exists", lambda name: True)

    assert registry.reconcile_tmux() == []
    assert s.status == SessionStatus.RUNNING


def test_reconcile_tmux_marks_a_killed_runner_crashed_while_its_tmux_lives_on(
    tmp_path: Path, monkeypatch
):
    """A runner killed before it could write `crashed` is caught by its lock.

    The launcher keeps tmux open for an hour after the runner dies, so tmux alone
    would keep reporting it alive.
    """
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "status.json").write_text(json.dumps({"status": "running"}))
    runner = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys, time; from sciencehands.app import runner_lock;"
            "runner_lock.hold(sys.argv[1]); print('held', flush=True); time.sleep(60)",
            str(ws),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert runner.stdout.readline().strip() == "held"
        registry = SessionRegistry(path=tmp_path / "sessions.json")
        s = _make_session()
        s.workspace_dir = str(ws)
        registry.register(s)
        monkeypatch.setattr(sm, "tmux_session_exists", lambda name: True)

        assert registry.reconcile_tmux() == []
        assert s.status == SessionStatus.RUNNING

        runner.kill()
        runner.wait()
        assert registry.reconcile_tmux() == [s]
        assert s.status == SessionStatus.CRASHED
        assert json.loads((ws / "status.json").read_text())["status"] == "crashed"
    finally:
        runner.kill()
        runner.wait()


def test_reconcile_tmux_marks_a_runner_that_exited_after_writing_stopped_stopped(
    tmp_path: Path, monkeypatch
):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "status.json").write_text(json.dumps({"status": "stopped"}))
    (ws / "runner.lock").write_text("")  # left by a runner that has exited
    registry = SessionRegistry(path=tmp_path / "sessions.json")
    s = _make_session()
    s.workspace_dir = str(ws)
    registry.register(s)
    monkeypatch.setattr(sm, "tmux_session_exists", lambda name: True)

    assert registry.reconcile_tmux() == []
    assert s.status == SessionStatus.STOPPED


def test_reconcile_tmux_tails_runner_log_for_last_error_context(
    tmp_path: Path, monkeypatch
):
    registry = SessionRegistry(path=tmp_path / "sessions.json")
    s = _make_session("sh_coadvisor_owner__repo_1")
    ws = tmp_path / "ws"
    ws.mkdir()
    s.workspace_dir = str(ws)
    lines = [f"line {i}" for i in range(100)]
    (ws / "runner.log").write_text("\n".join(lines))
    registry.register(s)

    logs: list[str] = []
    monkeypatch.setattr(sm, "_dbg", logs.append)
    monkeypatch.setattr(sm, "tmux_session_exists", lambda name: False)
    registry.reconcile_tmux()

    merged = "\n".join(logs)
    assert "last 40 lines" in merged
    assert "line 99" in merged
    assert "line 0" not in merged


def test_reconcile_tmux_alive_session_stays_running(tmp_path: Path, monkeypatch):
    """Session whose tmux IS alive must remain RUNNING after reconcile."""
    registry = SessionRegistry(path=tmp_path / "sessions.json")
    alive = _make_session("sh_coadvisor_owner__repo_alive")
    dead = _make_session("sh_coadvisor_owner__repo_dead")
    dead.tmux_session_name = "sh_coadvisor_owner__repo_dead"
    registry.register(alive)
    registry.register(dead)

    monkeypatch.setattr(
        sm,
        "tmux_session_exists",
        lambda name: name == alive.tmux_session_name,
    )
    registry.reconcile_tmux()

    assert alive.status == SessionStatus.RUNNING
    assert dead.status == SessionStatus.CRASHED


def test_reconcile_tmux_promotes_starting_session_with_owned_runner(
    tmp_path: Path, monkeypatch
):
    """Promotion requires runner ownership, not just a live launcher pane."""
    registry = SessionRegistry(path=tmp_path / "sessions.json")
    s = _make_session("sh_coadvisor_owner__repo_starting")
    s.status = SessionStatus.STARTING
    s.workspace_dir = str(tmp_path / "workspace")
    Path(s.workspace_dir).mkdir()
    registry.register(s)

    monkeypatch.setattr(sm, "tmux_session_exists", lambda name: True)
    with (Path(s.workspace_dir) / "runner.lock").open("w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        assert registry.reconcile_tmux() == []
    assert s.status == SessionStatus.RUNNING

    on_disk = json.loads((tmp_path / "sessions.json").read_text())
    assert on_disk["sessions"][s.session_id]["status"] == "running"


def test_reconcile_tmux_leaves_a_paused_session_paused(tmp_path: Path, monkeypatch):
    """A soft hold has a live pane too, so liveness must not clear it.

    `sciencehands pause` marks PAUSED and the runner holds between agent steps
    with tmux still up. Promoting on liveness alone would silently cancel the
    hold in the registry, and reconcile_run_control would then never restore it.
    """
    registry = SessionRegistry(path=tmp_path / "sessions.json")
    s = _make_session("sh_coadvisor_owner__repo_paused")
    s.status = SessionStatus.PAUSED
    registry.register(s)

    monkeypatch.setattr(sm, "tmux_session_exists", lambda name: True)
    registry.reconcile_tmux()

    assert s.status == SessionStatus.PAUSED


def test_reconcile_tmux_skips_already_stopped_sessions(tmp_path: Path, monkeypatch):
    """STOPPED/CRASHED sessions must not trigger a tmux check."""
    registry = SessionRegistry(path=tmp_path / "sessions.json")
    s = _make_session("sh_coadvisor_owner__repo_stopped")
    s.status = SessionStatus.STOPPED
    registry.register(s)

    checked: list[str] = []
    monkeypatch.setattr(sm, "tmux_session_exists", lambda name: checked.append(name) or False)
    registry.reconcile_tmux()

    assert checked == []


def test_stop_session_updates_runner_status_after_terminating_mid_turn(
    tmp_path: Path, monkeypatch
):
    registry = SessionRegistry(path=tmp_path / "sessions.json")
    manager = SessionManager(agent_role="coadvisor", registry=registry, max_cosolvers=2)
    session = _make_session("sh_cosolver_owner__repo_1")
    session.workspace_dir = str(tmp_path / "ws")
    workspace = Path(session.workspace_dir)
    workspace.mkdir()
    status_file = workspace / "status.json"
    status_file.write_text(json.dumps({"status": "running", "detail": "processing coadvisor_notification"}))
    registry.register(session)

    stopped = []
    monkeypatch.setattr(manager, "_stop_session_container", lambda current: stopped.append("container"))
    monkeypatch.setattr(sm, "tmux_kill_session", lambda name: stopped.append("tmux"))

    manager.stop_session(session.session_id)

    assert stopped == ["container", "tmux", "container"]
    assert session.status == SessionStatus.STOPPED
    assert json.loads((tmp_path / "sessions.json").read_text())["sessions"][session.session_id]["status"] == "stopped"
    assert json.loads(status_file.read_text())["status"] == "stopped"


def test_container_observation_failure_is_not_absence(monkeypatch):
    monkeypatch.setattr(
        sm.subprocess, "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 1, "", "Cannot connect to Docker"),
    )
    with pytest.raises(RuntimeError, match="Cannot observe container"):
        sm.container_exists("owned")


def test_container_observation_accepts_docker_missing_object_error(monkeypatch):
    monkeypatch.setattr(
        sm.subprocess, "run",
        lambda *a, **k: subprocess.CompletedProcess(
            a[0], 1, "", "error: no such object: owned"
        ),
    )
    assert sm.container_exists("owned") is False


def test_container_auto_removed_between_stop_and_rm_is_verified_success(monkeypatch):
    observations = iter((True, True, False))
    monkeypatch.setattr(sm, "container_exists", lambda _cid: next(observations))

    def run(command, **_kwargs):
        if command[1] == "rm":
            raise subprocess.CalledProcessError(1, command, stderr=b"Error: No such container")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(sm.subprocess, "run", run)
    sm.docker_stop_container("owned")


def test_container_removal_in_progress_waits_until_container_is_absent(monkeypatch):
    observations = iter((True, True, True, True, False))
    monkeypatch.setattr(sm, "container_exists", lambda _cid: next(observations))
    monkeypatch.setattr(sm.time, "sleep", lambda _delay: None)

    def run(command, **_kwargs):
        if command[1] == "rm":
            raise subprocess.CalledProcessError(
                1, command, stderr=b"Error: removal of container owned is already in progress"
            )
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(sm.subprocess, "run", run)
    sm.docker_stop_container("owned")


def test_failed_teardown_keeps_crash_status_and_handles(tmp_path, monkeypatch):
    registry = SessionRegistry(tmp_path / "sessions.json")
    manager = SessionManager(registry=registry, max_cosolvers=2)
    session = _make_session("crashed")
    session.status = SessionStatus.CRASHED
    session.workspace_dir = str(tmp_path / "workspace")
    Path(session.workspace_dir).mkdir()
    handle = Path(session.workspace_dir) / "container.id"
    handle.write_text("owned")
    registry.register(session)

    def fail(current):
        raise RuntimeError("Docker teardown failed")

    monkeypatch.setattr(manager, "_stop_session_container", fail)
    killed = []
    monkeypatch.setattr(sm, "tmux_kill_session", killed.append)
    with pytest.raises(RuntimeError, match="Docker teardown failed"):
        manager.stop_session(session.session_id)
    assert killed == [session.tmux_session_name]
    assert registry.get_by_id(session.session_id).status is SessionStatus.CRASHED
    assert handle.read_text() == "owned"


def test_issue_close_stops_cosolver_and_updates_runner_status(
    tmp_path: Path, monkeypatch
):
    registry = SessionRegistry(path=tmp_path / "sessions.json")
    manager = SessionManager(agent_role="coadvisor", registry=registry, max_cosolvers=2)
    cosolver = AgentSession(
        session_id="sh_cosolver_owner__repo__issue144",
        role=AgentRole.COSOLVER,
        repo="owner/repo",
        issue_number=144,
        tmux_session_name="sh_cosolver_owner__repo__issue144",
        status=SessionStatus.RUNNING,
        workspace_dir=str(tmp_path / "ws"),
    )
    workspace = Path(cosolver.workspace_dir)
    workspace.mkdir()
    status_file = workspace / "status.json"
    status_file.write_text(json.dumps({"status": "running", "detail": "processing coadvisor_notification"}))
    registry.register(cosolver)
    monkeypatch.setattr(manager, "_stop_session_container", lambda current: None)
    monkeypatch.setattr(sm, "tmux_kill_session", lambda name: None)

    assert manager.handle_issue_closed("owner/repo", 144) is True
    assert cosolver.status == SessionStatus.STOPPED
    assert json.loads(status_file.read_text())["status"] == "stopped"
    assert manager.handle_issue_closed("owner/repo", 144) is False


def test_start_session_removes_stale_files_before_launch(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(sm, "tmux_create_session", lambda **kwargs: None)
    registry = SessionRegistry(path=tmp_path / "sessions.json")
    mgr = SessionManager(agent_role="coadvisor", registry=registry, max_cosolvers=2)
    s = _make_session("sh_coadvisor_owner__repo_2")

    ws = Path(tmp_path) / ".sciencehands_runs" / s.session_id
    ws.mkdir(parents=True)
    stale_files = ("usage.json", "status.json", "usage.json.tmp", "runner.log")
    for stale in stale_files:
        (ws / stale).write_text("stale")

    mgr.start_session(s, "python /tmp/runner.py")
    for stale in stale_files:
        assert not (ws / stale).exists()
    assert (ws / "launch.sh").exists()


def test_start_session_writes_launcher_with_escaped_env_and_sanitized_name(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LLM_MODEL", "gpt-5-mini")
    created = {}

    def _create(name: str, command: str, working_dir: str | None = None):
        created["name"] = name
        created["command"] = command
        created["working_dir"] = working_dir

    monkeypatch.setattr(sm, "tmux_create_session", _create)
    registry = SessionRegistry(path=tmp_path / "sessions.json")
    mgr = SessionManager(agent_role="coadvisor", registry=registry, max_cosolvers=2)
    s = _make_session("sh-coadvisor:owner/repo")
    s.tmux_session_name = "sh-coadvisor:owner/repo"

    mgr.start_session(s, "python /tmp/runner.py", extra_env={"CUSTOM": "O'Hare"})
    ws = Path(tmp_path) / ".sciencehands_runs" / s.session_id
    launcher = (ws / "launch.sh").read_text()

    assert "export CUSTOM='O'\\''Hare'" in launcher
    assert "export LLM_MODEL='gpt-5-mini'" in launcher
    assert str(sm.paths.PACKAGE_ROOT.parent) in launcher
    assert s.tmux_session_name == "sh_coadvisor_owner_repo"
    assert created["name"] == "sh_coadvisor_owner_repo"


def test_missing_tmux_retains_accepted_inbox_work_and_reports_failure(
    tmp_path: Path, monkeypatch
):
    registry = SessionRegistry(path=tmp_path / "sessions.json")
    mgr = SessionManager(agent_role="coadvisor", registry=registry, max_cosolvers=2)
    s = _make_session("sh_coadvisor_owner__repo_3")
    s.workspace_dir = str(tmp_path / "ws")
    Path(s.workspace_dir).mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(sm, "tmux_session_exists", lambda name: False)
    mgr.send_message_to_session(s, _make_trigger())
    assert s.status == SessionStatus.CRASHED
    files = list((Path(s.workspace_dir) / "inbox").glob("trigger_*.json"))
    assert len(files) == 1
    assert json.loads(files[0].read_text())["key"] == _make_trigger().key
    assert s.status is SessionStatus.CRASHED


def test_send_message_to_session_success_path(tmp_path: Path, monkeypatch):
    registry = SessionRegistry(path=tmp_path / "sessions.json")
    mgr = SessionManager(agent_role="coadvisor", registry=registry, max_cosolvers=2)
    s = _make_session("sh_coadvisor_owner__repo_4")
    s.workspace_dir = str(tmp_path / "ws")
    Path(s.workspace_dir).mkdir(parents=True, exist_ok=True)

    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(sm, "tmux_session_exists", lambda name: True)
    monkeypatch.setattr(sm, "tmux_send_keys", lambda name, keys: calls.append((name, keys)))
    trig = _make_trigger()
    mgr.send_message_to_session(s, trig)

    inbox_files = list((Path(s.workspace_dir) / "inbox").glob("trigger_*.json"))
    assert len(inbox_files) == 1
    payload = json.loads(inbox_files[0].read_text())
    assert payload["key"] == trig.key
    assert calls == [(s.tmux_session_name, "")]
    assert s.last_trigger_key == trig.key


# ---- what reaches a runner ---------------------------------------------------


def _launcher_for(tmp_path, monkeypatch, session):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("SCIENCEHANDS_RUN_ROOT", raising=False)
    monkeypatch.setattr(sm, "tmux_create_session", lambda **kwargs: None)
    registry = SessionRegistry(path=tmp_path / "sessions.json")
    mgr = SessionManager(agent_role="coadvisor", registry=registry, max_cosolvers=2)
    mgr.start_session(session, "python /tmp/runner.py")
    return tmp_path / ".sciencehands_runs" / session.session_id / "launch.sh"


def test_launcher_exports_what_runners_read_even_where_tmux_would_drop_it(tmp_path, monkeypatch):
    """A tmux server that was already running hands new sessions its own env.

    These four used to reach a runner only when the daemon started tmux itself.
    """
    newly_forwarded = {
        "SCIENCEHANDS_TEAM": "SH_CFD_TEAM_0",   # picks the agent-team overlay
        "MCP_TOOL_TIMEOUT_SECONDS": "7200",
        "SCIENCEHANDS_CONTROL_DIR": str(tmp_path / "control"),
        "SCIENCEHANDS_PERSIST_CONVERSATIONS": "0",
    }
    forwarded_before = [
        "GH_TOKEN", "GITHUB_TOKEN", "SCIENCEHANDS_AUTH_DIR", "LLM_MODEL", "LLM_API_KEY",
        "LLM_BASE_URL", "SCIENCEHANDS_AGENT_SERVER_IMAGE", "SCIENCEHANDS_AGENT_SERVER_PORT",
        "SCIENCEHANDS_CONDENSER_MAX_TOKENS_OVERRIDE", "SCIENCEHANDS_CONDENSER_MAX_SIZE_OVERRIDE",
        "SANDBOX_VOLUMES", "USER", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_HEADERS", "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL", "OTEL_SERVICE_NAME",
    ]
    numeric_values = {
        "SCIENCEHANDS_AGENT_SERVER_PORT": "9010",
        "SCIENCEHANDS_CONDENSER_MAX_TOKENS_OVERRIDE": "12345",
        "SCIENCEHANDS_CONDENSER_MAX_SIZE_OVERRIDE": "17",
    }
    forwarded_values = {
        key: numeric_values.get(key, f"v-{key}") for key in forwarded_before
    }
    for key, value in newly_forwarded.items():
        monkeypatch.setenv(key, value)
    for key, value in forwarded_values.items():
        monkeypatch.setenv(key, value)

    launcher = _launcher_for(tmp_path, monkeypatch, _make_session("sh_coadvisor_owner__repo_0")).read_text()

    for key, value in newly_forwarded.items():
        assert f"export {key}='{value}'" in launcher
    for key, value in forwarded_values.items():
        assert f"export {key}='{value}'" in launcher
    assert f"export SCIENCEHANDS_SESSION_REGISTRY='{tmp_path / 'sessions.json'}'" in launcher


def test_the_advisor_token_is_written_only_into_the_advisors_launcher(tmp_path, monkeypatch):
    monkeypatch.setenv("HUMAN_ADVISOR_GH_TOKEN", "ghp_advisor_identity")

    coadvisor = _launcher_for(tmp_path, monkeypatch, _make_session("sh_coadvisor_owner__repo_0"))
    advisor_session = _make_session("sh_simulated_research_advisor_owner__repo_0")
    advisor_session.role = AgentRole.SIMULATED_RESEARCH_ADVISOR
    advisor = _launcher_for(tmp_path, monkeypatch, advisor_session)

    assert "HUMAN_ADVISOR_GH_TOKEN" not in coadvisor.read_text()
    assert "export HUMAN_ADVISOR_GH_TOKEN='ghp_advisor_identity'" in advisor.read_text()


def test_launcher_keeps_daemon_paths_when_settings_are_refreshed(tmp_path, monkeypatch):
    root = tmp_path / "runs"
    registry_path = tmp_path / "explicit" / "sessions.json"
    monkeypatch.setenv("SCIENCEHANDS_RUN_ROOT", str(root))
    monkeypatch.setattr(sm, "runner_env", lambda keys: {
        "SCIENCEHANDS_RUN_ROOT": str(tmp_path / "other"),
        "SCIENCEHANDS_SESSION_REGISTRY": str(tmp_path / "other" / "sessions.json"),
    })
    monkeypatch.setattr(sm, "tmux_create_session", lambda **kwargs: None)
    monkeypatch.setattr(sm, "tmux_session_exists", lambda name: False)
    mgr = SessionManager(
        agent_role="coadvisor", registry=SessionRegistry(path=registry_path), max_cosolvers=2
    )
    session = _make_session()
    mgr.start_session(session, "python /tmp/runner.py")
    launcher = (root / session.session_id / "launch.sh").read_text()
    assert f"export SCIENCEHANDS_RUN_ROOT='{root}'" in launcher
    assert f"export SCIENCEHANDS_SESSION_REGISTRY='{registry_path}'" in launcher


def test_the_launcher_holding_tokens_is_owner_only(tmp_path, monkeypatch):
    import stat

    launcher = _launcher_for(tmp_path, monkeypatch, _make_session("sh_coadvisor_owner__repo_0"))
    assert stat.S_IMODE(launcher.stat().st_mode) == 0o700


def test_restarting_a_crashed_session_replaces_its_leftover_tmux(tmp_path: Path, monkeypatch):
    """The launcher sleeps an hour after a crash; a restart must not collide with it."""
    monkeypatch.setenv("HOME", str(tmp_path))
    calls: list[str] = []
    monkeypatch.setattr(sm, "tmux_session_exists", lambda name: True)
    monkeypatch.setattr(sm.runner_lock, "runner_alive", lambda workspace: False)
    monkeypatch.setattr(sm, "tmux_kill_session", lambda name: calls.append(f"kill {name}"))
    monkeypatch.setattr(sm, "tmux_create_session", lambda **kw: calls.append(f"create {kw['name']}"))
    mgr = SessionManager(agent_role="coadvisor",
                         registry=SessionRegistry(path=tmp_path / "sessions.json"),
                         max_cosolvers=2)
    s = _make_session("sh_coadvisor_owner__repo_0")

    mgr.start_session(s, "python /tmp/runner.py")

    assert calls == ["kill sh_coadvisor_owner__repo_0", "create sh_coadvisor_owner__repo_0"]


def test_the_launcher_names_the_tmux_session_that_actually_exists(tmp_path: Path, monkeypatch):
    """Its `tmux attach -t` hint once printed the unsanitized name, which fails."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(sm, "tmux_create_session", lambda **kw: None)
    mgr = SessionManager(agent_role="coadvisor",
                         registry=SessionRegistry(path=tmp_path / "sessions.json"),
                         max_cosolvers=2)
    s = _make_session("sh_coadvisor_owner-x__repo_0")
    s.tmux_session_name = "sh_coadvisor_owner-x__repo_0"

    mgr.start_session(s, "python /tmp/runner.py")

    launcher = (tmp_path / ".sciencehands_runs" / s.session_id / "launch.sh").read_text()
    assert "tmux attach -t sh_coadvisor_owner_x__repo_0)" in launcher
    assert "owner-x" not in launcher.split("tmux attach -t", 1)[1].split(")", 1)[0]


def test_private_tmux_dir_teardown_without_tmux(tmp_path, monkeypatch) -> None:
    """The conftest teardown must not fail, or leak its directory, without tmux."""
    from tests.conftest import _remove_private_tmux_dir

    empty_bin = tmp_path / "bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    target = tmp_path / "sh-tmux-x"
    target.mkdir()
    (target / "default").write_text("")

    _remove_private_tmux_dir(target)

    assert not target.exists()
