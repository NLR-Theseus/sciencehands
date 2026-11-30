"""Tests for `run_app.sh --clear-sessions` (app.clear_previous_sessions).

This is where leaked agent containers come from. The clear deletes the session
registry and the repo's workspaces in the run root — and `container.id`, the only handle on a
detached agent server, lives inside the run root. Reap after that point and you
cannot reap at all: the container keeps polling GitHub for the life of the host
with nothing left on disk able to name it.

Hermetic: docker and tmux are stubbed; nothing here runs a container.
"""

from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest

from sciencehands.app import app, session_manager as sm
from sciencehands.app.data_models import AgentRole, AgentSession, SessionStatus

REPO = "o/r"


@pytest.fixture
def host(tmp_path, monkeypatch):
    """A run root, a session registry, and recording stubs for docker/tmux."""

    class Host:
        def __init__(self):
            self.runs = tmp_path / "runs"
            self.runs.mkdir()
            self.registry = tmp_path / "sessions.json"
            self.events: list = []
            self.containers: dict = {}  # container name -> session id
            self.tmux_sessions = set()

        def session(self, session_id, *, container_id=None, repo=REPO):
            """Write a registry row (and its workspace) for one session."""
            ws = self.runs / session_id
            ws.mkdir(parents=True, exist_ok=True)
            if container_id:
                (ws / "container.id").write_text(f"{container_id}\n")
                self.containers[container_id] = session_id
            self.tmux_sessions.add(f"tmux_{session_id}")
            s = AgentSession(
                session_id=session_id,
                role=AgentRole.COADVISOR,
                repo=repo,
                tmux_session_name=f"tmux_{session_id}",
                workspace_dir=str(ws),
                status=SessionStatus.RUNNING,
            )
            rows = {}
            if self.registry.exists():
                rows = json.loads(self.registry.read_text()).get("sessions", {})
            rows[session_id] = s.to_dict()
            self.registry.write_text(json.dumps({"sessions": rows}))
            return s

        def clear(self):
            app.clear_previous_sessions(REPO, self.registry)

    h = Host()
    monkeypatch.setenv("SCIENCEHANDS_RUN_ROOT", str(h.runs))
    monkeypatch.setenv("SCIENCEHANDS_CONTROL_DIR", str(tmp_path / "control"))
    def stop_container(cid):
        h.events.append(("docker", cid))
        h.containers.pop(cid, None)
    def kill_tmux(name):
        if name in h.tmux_sessions:
            h.events.append(("tmux", name))
            h.tmux_sessions.remove(name)
    monkeypatch.setattr(sm, "docker_stop_container", stop_container)
    monkeypatch.setattr(sm, "container_exists", lambda cid: cid in h.containers)
    monkeypatch.setattr(sm, "tmux_session_exists", lambda name: name in h.tmux_sessions)
    monkeypatch.setattr(sm, "tmux_kill_session", kill_tmux)

    def _docker_out(args):
        if args[0] == "ps":
            return "\n".join(h.containers) + "\n"
        if args[0] == "inspect":
            session_id = h.containers.get(args[1])
            if session_id is None:
                return "/etc/localtime\n"
            return f"{h.runs / session_id / 'agent_conversations'}\n"
        return ""

    monkeypatch.setattr(sm, "_docker_out", _docker_out)
    # No run_root() stub on purpose: the SCIENCEHANDS_RUN_ROOT above is the only
    # thing keeping the rmtree off the operator's real workspace, so the test
    # fails loudly if this path ever stops honouring it.
    return h


def test_the_container_is_stopped_before_its_workspace_is_deleted(host):
    """The whole reason this function exists.

    container.id lives in the workspace. Deleting the run root first strands the
    container permanently — so the stop has to happen while the id is still
    readable, and the test has to prove the order, not just that both happened.
    """
    host.session("sh_coadvisor_o__r_0", container_id="c0ffee")
    host.clear()

    assert host.events == [("docker", "c0ffee"), ("tmux", "tmux_sh_coadvisor_o__r_0")]
    assert not (host.runs / "sh_coadvisor_o__r_0").exists()
    assert json.loads(host.registry.read_text())["sessions"] == {}


def test_a_leaked_container_no_registry_row_claims_is_still_reaped(host):
    """What an earlier clear left behind: a live agent server, no host record.

    Docker can still attribute it to this repo by the run-root bind mount, and
    this is the only moment anyone looks — so the sweep runs here even though the
    registry has nothing to say about it.
    """
    host.registry.write_text(json.dumps({"sessions": {}}))
    host.containers["agent-server-a7c06073"] = "sh_cosolver_o__r__issue320"
    host.clear()

    assert host.events == [("docker", "agent-server-a7c06073")]


def test_a_leak_is_reaped_even_when_the_registry_file_is_gone(host):
    """--clear-sessions deletes the registry, so the *next* run finds no file at
    all. That must not skip the sweep, or the leak is permanent."""
    host.containers["agent-server-a7c06073"] = "sh_coadvisor_o__r_0"
    assert not host.registry.exists()
    host.clear()

    assert host.events == [("docker", "agent-server-a7c06073")]


def test_another_repos_containers_and_sessions_survive_the_clear(host):
    """--clear-sessions is scoped to the repo being launched. Killing a container
    for a repo the operator did not name is not recoverable."""
    host.containers["agent-server-ours"] = "sh_coadvisor_o__r_0"
    host.containers["agent-server-theirs"] = "sh_coadvisor_o__other_0"
    other = host.session("sh_coadvisor_o__other_0", repo="o/other", container_id="other-container")
    host.clear()

    assert host.events == [("docker", "agent-server-ours")]
    assert host.containers["other-container"] == other.session_id
    assert (host.runs / other.session_id).exists()
    assert other.session_id in json.loads(host.registry.read_text())["sessions"]


def test_only_this_repos_workspaces_are_deleted_from_the_shared_run_root(host):
    """The run root holds every repo's sessions; the clear used to rmtree all of it."""
    for sid in ("sh_coadvisor_o__r_0", "sh_cosolver_o__r__issue7", "sh_swe_o__r__1794600000000"):
        (host.runs / sid).mkdir()
    own_files = host.runs / "repos" / "o__r"
    own_files.mkdir(parents=True)
    (own_files / "daemon-state.json").write_text("{}")
    others = ["sh_coadvisor_o__other_0", "sh_coadvisor_o__r-extra_0", "sh_cosolver_o__r-extra__issue7"]
    for sid in others:
        (host.runs / sid).mkdir()
    (host.runs / "repos" / "o__other").mkdir()

    host.clear()

    assert sorted(p.name for p in host.runs.iterdir()) == sorted(others + ["repos"])
    assert sorted(p.name for p in (host.runs / "repos").iterdir()) == ["o__other", "o__r"]
    assert (own_files / "daemon-state.json").exists()


def test_an_unreadable_registry_keeps_resources_and_a_failed_hold(host):
    from sciencehands.app import control
    host.registry.write_text("{not json")
    host.containers["agent-server-a7c06073"] = "sh_coadvisor_o__r_0"
    with pytest.raises(RuntimeError, match="session registry"):
        host.clear()
    assert host.events == []
    assert host.registry.read_text() == "{not json"
    assert control.read_control(REPO).reset_hold == "clear-failed"


def test_clear_sessions_can_retry_its_own_failed_hold(host):
    from sciencehands.app import control

    host.registry.write_text("{not json")
    with pytest.raises(RuntimeError):
        host.clear()
    assert control.read_control(REPO).reset_hold == "clear-failed"

    host.registry.unlink()
    host.clear()
    assert not control.read_control(REPO).reset_hold


def test_a_session_that_never_reached_a_container_still_loses_its_pane(host):
    host.session("sh_coadvisor_o__r_0")  # no container.id written
    host.clear()
    assert host.events == [("tmux", "tmux_sh_coadvisor_o__r_0")]


def test_clear_preserves_other_repo_rows_in_an_explicit_shared_registry(host):
    host.session("sh_coadvisor_o__r_0")
    host.session("sh_coadvisor_o__other_0", repo="o/other")
    host.clear()
    rows = json.loads(host.registry.read_text())["sessions"]
    assert set(rows) == {"sh_coadvisor_o__other_0"}
    assert host.events == [("tmux", "tmux_sh_coadvisor_o__r_0")]


def test_clear_preserves_role_state_until_the_daemon_clears_it(host, monkeypatch):
    from sciencehands import paths

    monkeypatch.delenv("SCIENCEHANDS_SESSION_REGISTRY", raising=False)
    monkeypatch.delenv("STATE_PATH", raising=False)
    host.registry = paths.session_registry_path(repo=REPO)
    host.registry.parent.mkdir(parents=True)
    host.session("sh_coadvisor_o__r_0", container_id="c0ffee")
    state_path = paths.daemon_state_path(repo=REPO)
    app.save_state(state_path, app.load_state(state_path))
    host.clear()
    assert host.runs.exists()
    assert json.loads(host.registry.read_text())["sessions"] == {}
    assert state_path.exists()
    assert not (host.runs / "sh_coadvisor_o__r_0").exists()
    registry = sm.SessionRegistry(path=host.registry)
    registry.save()
    app.save_state(state_path, app.load_state(state_path))
    assert host.registry.is_file()
    assert app.load_state(state_path)["team_discussion_number"] is None


@pytest.mark.parametrize("cleanup_succeeds", [True, False])
def test_container_owned_workspace_is_reclaimed_or_kept_for_retry(
    host, monkeypatch, cleanup_succeeds,
):
    from sciencehands.app import control

    session = host.session("sh_coadvisor_o__r_0", container_id="c0ffee")
    workspace = host.runs / session.session_id
    rmtree = app.shutil.rmtree
    attempts = []
    commands = []

    def remove(path):
        attempts.append(path)
        if len(attempts) == 1:
            raise PermissionError("container-owned events")
        rmtree(path)

    def reclaim(command, **kwargs):
        commands.append(command)
        assert f"type=bind,src={workspace},dst=/session" in command
        assert command[command.index("--network") + 1] == "none"
        return SimpleNamespace(
            returncode=0 if cleanup_succeeds else 1,
            stderr="" if cleanup_succeeds else "ownership repair denied",
            stdout="",
        )

    monkeypatch.setattr(app.shutil, "rmtree", remove)
    monkeypatch.setattr(subprocess, "run", reclaim)
    if cleanup_succeeds:
        host.clear()
        assert not workspace.exists()
        assert not json.loads(host.registry.read_text())["sessions"]
        assert not control.read_control(REPO).reset_hold
    else:
        with pytest.raises(RuntimeError, match="ownership repair denied"):
            host.clear()
        assert workspace.exists()
        assert session.session_id in json.loads(host.registry.read_text())["sessions"]
        assert control.read_control(REPO).reset_hold == "clear-failed"
    assert len(commands) == 1
