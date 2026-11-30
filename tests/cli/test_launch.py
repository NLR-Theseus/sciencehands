"""Tests for sciencehands.launch — what `sciencehands start` does besides settings."""

from __future__ import annotations

import signal
import subprocess
import sys
from types import SimpleNamespace

import pytest

from sciencehands import launch


@pytest.fixture
def secrets_file(tmp_path):
    """A secrets.env that exists — preflight requires one (see the tests below)."""
    path = tmp_path / "secrets.env"
    path.write_text("export GH_TOKEN=ghp_x\n")
    return path


class FakeProc:
    def __init__(self, rc=0, *, pid=100, interrupts=0, ignores_terminate=False, on_wait=None):
        self.rc = rc
        self.pid = pid
        self.interrupts = interrupts
        self.ignores_terminate = ignores_terminate
        self.on_wait = on_wait
        self.returncode = None
        self.events = []

    def wait(self, timeout=None):
        if timeout is not None:
            self.events.append(("wait", timeout))
            if self.ignores_terminate:
                raise subprocess.TimeoutExpired("advisor", timeout)
            self.returncode = -signal.SIGTERM
            return self.returncode
        if self.on_wait:
            self.on_wait()
        if self.interrupts:
            self.interrupts -= 1
            self.events.append("^C")
            raise KeyboardInterrupt
        self.returncode = self.rc
        return self.rc

    def poll(self):
        return self.returncode

    def terminate(self):
        self.events.append("terminate")

    def kill(self):
        self.events.append("kill")


def _popen(*procs):
    calls = []
    queue = list(procs)

    def popen(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return queue.pop(0)

    return popen, calls


# ---- commands ----------------------------------------------------------------


def test_the_daemon_runs_under_this_interpreter():
    cmd = launch.daemon_command(["--repo", "o/r"])
    assert cmd[0] == sys.executable
    assert cmd[1].endswith("sciencehands/app/app.py")
    assert cmd[2:] == ["--repo", "o/r"]


@pytest.mark.parametrize("state_args", [["--state", "/main.json"], ["--state=/main.json"]])
def test_advisor_flags_follow_forwarded_ones_without_main_state(monkeypatch, tmp_path, state_args):
    monkeypatch.setenv("HOME", str(tmp_path))
    forwarded = ["--repo", "o/r", "--agent-role", "coadvisor"]
    cmd = launch.advisor_command([*forwarded, *state_args], "level2.yaml")

    tail = cmd[len(launch.daemon_command(forwarded)):]
    assert tail[:4] == ["--agent-role", "simulated_research_advisor", "--agent-role-config", "level2.yaml"]
    assert tail[4:6] == ["--tag", "alex"]
    assert len(tail) == 6


@pytest.mark.parametrize("args", [["--state"], ["--state", "--repo", "o/r"]])
def test_advisor_rejects_missing_state_override_value(args):
    with pytest.raises(ValueError, match="--state requires a path"):
        launch.advisor_command(args, "level2.yaml")


# ---- supervision ---------------------------------------------------------------


def test_without_the_advisor_only_the_daemon_starts(monkeypatch):
    daemon = FakeProc(rc=3)
    popen, calls = _popen(daemon)

    rc = launch.run({"A": "1"}, ["--repo", "o/r"], popen=popen, log=lambda m: None)

    assert rc == 3
    assert len(calls) == 1
    assert calls[0][1]["env"] == {"A": "1"}


def test_the_advisor_starts_first_in_its_own_session_and_stops_after_the_daemon(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    advisor, daemon = FakeProc(pid=7), FakeProc(rc=0)
    popen, calls = _popen(advisor, daemon)

    rc = launch.run({}, ["--repo", "o/r"], with_advisor=True, popen=popen, log=lambda m: None)

    assert rc == 0
    advisor_cmd, advisor_kw = calls[0]
    assert "simulated_research_advisor" in advisor_cmd
    assert advisor_kw["start_new_session"] is True
    assert advisor_kw["stdout"].name == str(tmp_path / ".sciencehands_simulated_research_advisor.log")
    assert advisor_kw["stdout"].closed
    assert advisor.events == ["terminate", ("wait", 15)]


def test_advisor_does_not_inherit_main_state_override(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    popen, calls = _popen(FakeProc(), FakeProc())
    launch.run(
        {"STATE_PATH": "/main.json", "SCIENCEHANDS_RUN_ROOT": "/runs"},
        ["--repo", "o/r"], with_advisor=True, popen=popen, log=lambda m: None,
    )
    assert "STATE_PATH" not in calls[0][1]["env"]
    assert calls[1][1]["env"]["STATE_PATH"] == "/main.json"


def test_advisor_mode_turns_the_main_daemons_rate_limit_off(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    popen, calls = _popen(FakeProc(), FakeProc())
    launch.run(
        {"SCIENCEHANDS_TRIGGER_RATE_LIMIT": "5"}, ["--repo", "o/r"],
        with_advisor=True, popen=popen, log=lambda m: None,
    )
    assert calls[1][1]["env"]["SCIENCEHANDS_TRIGGER_RATE_LIMIT"] == "0"


def test_without_the_advisor_the_rate_limit_is_left_alone():
    popen, calls = _popen(FakeProc())
    launch.run({"SCIENCEHANDS_TRIGGER_RATE_LIMIT": "5"}, ["--repo", "o/r"], popen=popen, log=lambda m: None)
    assert calls[0][1]["env"]["SCIENCEHANDS_TRIGGER_RATE_LIMIT"] == "5"


def test_advisor_log_path_can_be_set_by_the_caller(monkeypatch, tmp_path):
    advisor, daemon = FakeProc(pid=7), FakeProc(rc=0)
    popen, calls = _popen(advisor, daemon)
    advisor_log = tmp_path / "logs" / "simulated_research_advisor.log"
    monkeypatch.setenv("SCIENCEHANDS_ADVISOR_LOG", str(advisor_log))

    launch.run({}, [], with_advisor=True, popen=popen, log=lambda m: None)

    assert calls[0][1]["stdout"].name == str(advisor_log)
    assert advisor_log.parent.is_dir()


def test_an_advisor_that_ignores_terminate_is_killed(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    advisor = FakeProc(ignores_terminate=True)
    popen, _ = _popen(advisor, FakeProc())

    launch.run({}, [], with_advisor=True, popen=popen, log=lambda m: None)

    assert advisor.events == ["terminate", ("wait", 15), "kill"]


def test_the_advisor_is_stopped_even_if_the_daemon_never_starts(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    advisor = FakeProc()
    calls = []

    def popen(cmd, **kwargs):
        calls.append(cmd)
        if len(calls) == 2:
            raise OSError("exec failed")
        return advisor

    with pytest.raises(OSError):
        launch.run({}, [], with_advisor=True, popen=popen, log=lambda m: None)
    assert "terminate" in advisor.events


def test_ctrl_c_is_left_to_the_daemon_then_escalates():
    daemon = FakeProc(rc=130, interrupts=3)
    popen, _ = _popen(daemon)

    assert launch.run({}, [], popen=popen, log=lambda m: None) == 130
    # The daemon receives the first ^C itself, so that one only keeps us waiting.
    assert daemon.events == ["^C", "^C", "terminate", "^C", "kill"]


def test_a_daemon_killed_by_a_signal_exits_like_a_shell_would():
    popen, _ = _popen(FakeProc(rc=-signal.SIGTERM))
    assert launch.run({}, [], popen=popen, log=lambda m: None) == 128 + signal.SIGTERM


def test_sigterm_is_passed_on_to_the_daemon_and_the_handler_restored():
    before = signal.getsignal(signal.SIGTERM)
    daemon = FakeProc(on_wait=lambda: signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None))
    popen, _ = _popen(daemon)

    launch.run({}, [], popen=popen, log=lambda m: None)

    assert "terminate" in daemon.events
    assert signal.getsignal(signal.SIGTERM) is before


# ---- environment and host checks ----------------------------------------------


def test_with_venv_fills_in_an_unactivated_venv(monkeypatch):
    monkeypatch.setattr(launch.sys, "prefix", "/proj/.venv")
    monkeypatch.setattr(launch.sys, "base_prefix", "/usr")
    assert launch.with_venv({})["VIRTUAL_ENV"] == "/proj/.venv"
    assert launch.with_venv({"VIRTUAL_ENV": "/other"})["VIRTUAL_ENV"] == "/other"

    monkeypatch.setattr(launch.sys, "base_prefix", "/proj/.venv")
    assert "VIRTUAL_ENV" not in launch.with_venv({})


def test_preflight_tells_a_missing_docker_from_a_stopped_one(monkeypatch, secrets_file):
    monkeypatch.setattr(launch.shutil, "which", lambda name: None)
    ran = []
    monkeypatch.setattr(launch.subprocess, "run", lambda *a, **k: ran.append(a))

    problems = launch.preflight(secrets_file)

    assert any("tmux" in p for p in problems)
    assert any("docker is not installed" in p for p in problems)
    assert ran == []  # no point asking a daemon that has no client

    monkeypatch.setattr(launch.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(launch.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=1))
    assert launch.preflight(secrets_file) == ["Docker is not running. Start Docker and try again."]


def test_preflight_passes_when_everything_is_there(monkeypatch, secrets_file):
    monkeypatch.setattr(launch.shutil, "which", lambda name: "/usr/bin/tmux")
    monkeypatch.setattr(launch.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0))
    assert launch.preflight(secrets_file) == []


def test_preflight_catches_a_missing_secrets_env_before_the_first_agent_does(
    monkeypatch, tmp_path
):
    """base_runner copies it into every container with no existence check, so without
    this the daemon starts happily and dies on its first session."""
    monkeypatch.setattr(launch.shutil, "which", lambda name: "/usr/bin/tmux")
    monkeypatch.setattr(launch.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0))

    (problem,) = launch.preflight(tmp_path / "secrets.env")

    assert "is missing" in problem and "sciencehands init" in problem


def test_preflight_defaults_to_the_repo_secrets_file(monkeypatch, tmp_path):
    monkeypatch.setattr(launch.shutil, "which", lambda name: "/usr/bin/tmux")
    monkeypatch.setattr(launch.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0))
    monkeypatch.setattr(launch.settings, "secrets_env_file", lambda: tmp_path / "from-settings.env")

    (problem,) = launch.preflight()

    assert "from-settings.env is missing" in problem
