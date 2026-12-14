"""Unit tests for the team-management heartbeat and the swe-agent role.

Pure host-level logic — no Docker, network, or LLM. Covers:
  - HeartbeatConfig.snap_hours grid behavior + load_heartbeat_config validation
  - maybe_build_heartbeat_trigger: priming, not-due, due (+ reschedule/window reset)
  - build_activity_digest (fake GitHub client) incl. error resilience
  - schedule_next_heartbeat outbox action → state reschedule (via execute_actions)
  - route_to_swe_agent creation + max_swe_agents cap enforcement
  - load_max_swe_agents default/parse/validation
  - handler + role-config wiring for the swe-agent

Run:
    pytest tests/agents/test_heartbeat_and_swe_agent.py
"""

from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path

import pytest

from sciencehands.app import heartbeat
from sciencehands.app import session_manager as sm
from sciencehands.app.actions import AgentAction, execute_actions
from sciencehands.app.data_models import AgentRole, AgentSession, SessionStatus, Trigger
from sciencehands.app.heartbeat import HeartbeatConfig, load_heartbeat_config
from sciencehands.app.role_config import (
    load_max_swe_agents,
    load_role_config,
)
from sciencehands.app.session_manager import SessionManager, SessionRegistry


class FakeGH:
    def get(self, path, params=None):
        if path.endswith("/issues"):
            return [
                {"number": 42, "state": "open", "title": "EDA"},
                {
                    "number": 60,
                    "state": "closed",
                    "title": "CI fix",
                    "pull_request": {},
                },
            ]
        if path.endswith("/commits"):
            return [{"sha": "abc1234ff", "commit": {"message": "do thing\n\nbody"}}]
        return []


class BoomGH:
    def get(self, path, params=None):
        raise RuntimeError("boom")


def _mgr(tmp_path: Path, max_swe_agents: int = 4) -> SessionManager:
    reg = SessionRegistry(path=tmp_path / "sessions.json")
    return SessionManager(
        agent_role="coadvisor",
        registry=reg,
        max_cosolvers=6,
        max_swe_agents=max_swe_agents,
    )


def test_snap_and_validation():
    hb = HeartbeatConfig(30, 0.5, 6.0, 0.5)
    assert hb.snap_hours(0.3) == 0.5
    assert hb.snap_hours(0.7) == 0.5
    assert hb.snap_hours(1.2) == 1.0
    assert hb.snap_hours(5.9) == 6.0
    assert hb.snap_hours(99) == 6.0
    assert hb.snap_hours("bad") == 6.0

    # Validate invariants, not specific values (operators tweak these in-config).
    cfg, p = load_role_config("coadvisor", "default.yaml")
    loaded = load_heartbeat_config(cfg, p)
    assert loaded.first_minutes >= 0
    assert 0 < loaded.min_hours <= loaded.max_hours
    assert loaded.mode in ("dynamic", "static")

    with pytest.raises(SystemExit):
        load_heartbeat_config({"heartbeat_interval_min_hours": 0}, p)
    with pytest.raises(SystemExit):
        load_heartbeat_config(
            {"heartbeat_interval_min_hours": 5, "heartbeat_interval_max_hours": 1}, p
        )
    with pytest.raises(SystemExit):
        load_heartbeat_config({"time_to_first_heartbeat_minutes": "x"}, p)


def test_maybe_build_heartbeat_trigger(tmp_path):
    cfg = HeartbeatConfig(30, 0.5, 6.0, 0.5)
    mgr = _mgr(tmp_path)

    # First call with empty state: primes next_at, returns None.
    state: dict = {}
    t = heartbeat.maybe_build_heartbeat_trigger(state, mgr, "o/r", cfg, gh=FakeGH())
    assert t is None
    assert state["heartbeat"]["next_at"] > time.time()

    # Not due yet.
    t = heartbeat.maybe_build_heartbeat_trigger(state, mgr, "o/r", cfg, gh=FakeGH())
    assert t is None

    # Force due.
    state["heartbeat"]["next_at"] = time.time() - 1
    state["heartbeat"]["window_start_at"] = time.time() - 3600
    t = heartbeat.maybe_build_heartbeat_trigger(state, mgr, "o/r", cfg, gh=FakeGH())
    assert t is not None and t.kind == "team_heartbeat"
    assert "Repo activity since the last heartbeat" in (t.body or "")
    assert "#42" in (t.body or "") and "abc1234" in (t.body or "")
    assert state["heartbeat"]["next_at"] > time.time()
    assert abs(state["heartbeat"]["window_start_at"] - time.time()) < 5


def test_heartbeat_body_lists_stopped_and_crashed_identity_cosolvers(tmp_path):
    mgr = _mgr(tmp_path)

    def add_cosolver(session_id, issue, status, identity="ResearchAgent", phase=None):
        ws = tmp_path / session_id
        ws.mkdir()
        if phase:
            (ws / "status.json").write_text(json.dumps({"status": phase}))
        mgr.registry.register(
            AgentSession(
                session_id=session_id,
                role=AgentRole.COSOLVER,
                repo="o/r",
                status=status,
                tmux_session_name=session_id,
                workspace_dir=str(ws),
                issue_number=issue,
                identity=identity,
            )
        )

    add_cosolver("active", 10, SessionStatus.RUNNING, phase="running")
    add_cosolver("waiting", 11, SessionStatus.RUNNING, phase="idle")
    add_cosolver("stopped", 12, SessionStatus.STOPPED)
    add_cosolver("crashed", 13, SessionStatus.CRASHED)
    add_cosolver("generic", 14, SessionStatus.RUNNING, identity=None)
    add_cosolver("generic_crashed", 15, SessionStatus.CRASHED, identity=None)

    body = heartbeat._build_heartbeat_body(
        mgr,
        "o/r",
        "No tracked repo activity.",
        HeartbeatConfig(30, 0.5, 6.0, 0.5),
    )

    # The registry says only "running"; the runner's own phase says idle.
    # A crashed team member is listed so the coadvisor can tell the humans.
    assert (
        "ResearchAgent: issues #10, #11, #12, #13 [running, idle, stopped, crashed]"
        in body
    )
    assert "1 generic cosolver(s) active" in body
    normalized_body = " ".join(body.split())
    assert "answer questions about completed work" in normalized_body
    assert "take on a new task" in normalized_body
    assert "revise completed work" in normalized_body


def test_heartbeat_body_template_is_configurable(tmp_path):
    role_config, source_path = load_role_config("coadvisor", "default.yaml")
    assert role_config["heartbeat_body_template"] == "team_management_heartbeat.aa.j2"
    cfg = load_heartbeat_config(role_config, source_path)
    assert cfg.body_template == "team_management_heartbeat.aa.j2"
    body = heartbeat._build_heartbeat_body(
        _mgr(tmp_path), "o/r", "No tracked repo activity.", cfg
    )
    assert body.startswith("TEAM-MANAGEMENT HEARTBEAT")

    with pytest.raises(SystemExit, match="heartbeat_body_template"):
        load_heartbeat_config(
            {"heartbeat_body_template": "../system_prompt.j2"}, source_path
        )


def test_digest_resilience():
    d = heartbeat.build_activity_digest(BoomGH(), "o/r", "2026-01-01T00:00:00+00:00")
    assert "could not list" in d
    d2 = heartbeat.build_activity_digest(
        FakeGH(), "bad-slug", "2026-01-01T00:00:00+00:00"
    )
    assert "unavailable" in d2


def test_schedule_action(tmp_path):
    cfg = HeartbeatConfig(30, 0.5, 6.0, 0.5)
    state = {"heartbeat": {"next_at": time.time() + 99999}}
    action = AgentAction(action="schedule_next_heartbeat", payload={"hours": 1.3})
    execute_actions(
        [action], _mgr(tmp_path), "runner.py", dry_run=True, state=state, heartbeat_cfg=cfg
    )
    expected = time.time() + 1.5 * 3600
    assert abs(state["heartbeat"]["next_at"] - expected) < 10

    # Missing context must not raise.
    execute_actions([action], _mgr(tmp_path), "runner.py", dry_run=True)


def test_route_to_swe_agent_and_cap(tmp_path):
    mgr = _mgr(tmp_path, max_swe_agents=2)
    t = Trigger(
        kind="swe_agent_task",
        url="",
        title="x",
        body="bump dep",
        actor="a",
        key="k",
        repo="o/r",
        number=None,
    )
    d = mgr.route_to_swe_agent(t)
    assert not d.rejected_reason and d.targets
    sess = d.targets[0].session
    assert sess.role == AgentRole.SWE_AGENT
    assert sess.session_id.startswith("sh_swe_o__r__")

    # Fill the cap with registered swe-agents and expect rejection.
    for i in range(2):
        mgr.registry.register(
            AgentSession(
                session_id=f"sh_swe_o__r__{i}",
                role=AgentRole.SWE_AGENT,
                repo="o/r",
                status=SessionStatus.RUNNING,
            )
        )
    d2 = mgr.route_to_swe_agent(t)
    assert d2.rejected_reason


def test_max_swe_agents_loader():
    _, p = load_role_config("coadvisor", "default.yaml")
    assert load_max_swe_agents({"max_swe_agents": 0}, p) == 0
    with pytest.raises(SystemExit):
        load_max_swe_agents({"max_swe_agents": "x"}, p)
    with pytest.raises(SystemExit):
        load_max_swe_agents({"max_swe_agents": -1}, p)


def test_static_mode(tmp_path):
    p = Path("x")
    cfg = load_heartbeat_config(
        {
            "heartbeat_mode": "static",
            "heartbeat_static_interval_hours": 3.0,
            "time_to_first_heartbeat_minutes": 1,
        },
        p,
    )
    assert cfg.is_static
    assert cfg.fallback_interval_hours() == 3.0

    # A static beat reschedules at the fixed interval (~3h), not max_hours.
    mgr = _mgr(tmp_path)
    state = {
        "heartbeat": {"next_at": time.time() - 1, "window_start_at": time.time() - 60}
    }
    t = heartbeat.maybe_build_heartbeat_trigger(state, mgr, "o/r", cfg, gh=FakeGH())
    assert t is not None
    assert abs(state["heartbeat"]["next_at"] - (time.time() + 3.0 * 3600)) < 10

    # apply_next_heartbeat is a no-op in static mode (cadence is daemon-controlled).
    before = state["heartbeat"]["next_at"]
    ret = heartbeat.apply_next_heartbeat(state, cfg, 0.5)
    assert ret is None
    assert state["heartbeat"]["next_at"] == before

    with pytest.raises(SystemExit):
        load_heartbeat_config({"heartbeat_mode": "weird"}, p)
    with pytest.raises(SystemExit):
        load_heartbeat_config({"heartbeat_static_interval_hours": 0}, p)


def test_wiring():
    from sciencehands import handlers

    handlers._load_handlers()
    assert "delegate_to_swe_agent" in handlers.HANDLERS
    assert "schedule_next_heartbeat" in handlers.HANDLERS
    swe_cfg, _ = load_role_config("swe-agent", "default.yaml")
    assert swe_cfg.get("role") == "swe-agent"
    assert "default" in swe_cfg and "default_no_docker" in swe_cfg


def _patch_fake_tmux(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Stub session_manager tmux/docker side-effects without a real tmux server."""
    seen: dict = {}
    monkeypatch.setattr(sm, "tmux_session_exists", lambda name: True)
    monkeypatch.setattr(sm, "tmux_send_keys", lambda name, keys: None)
    monkeypatch.setattr(sm, "tmux_kill_session", lambda name: seen.__setitem__("killed", name))
    monkeypatch.setattr(sm, "docker_stop_container", lambda cid: seen.__setitem__("docker", cid))
    monkeypatch.setattr(sm, "session_runner_alive", lambda session: False)

    def containers(session):
        recorded = Path(session.workspace_dir) / "container.id"
        if recorded.exists():
            cid = recorded.read_text().strip()
            if seen.get("docker") != cid:
                return [cid]
        return []

    monkeypatch.setattr(sm, "session_container_ids", containers)
    return seen


def test_close_session_action(tmp_path, monkeypatch):
    mgr = _mgr(tmp_path)
    ws = tmp_path / "close1"
    ws.mkdir()
    # The runner records the detached container id here; stop_session must reap it.
    (ws / "container.id").write_text("deadbeefc0ntainer\n")
    sess = AgentSession(
        session_id="sh_cosolver_o__r__issue7",
        role=AgentRole.COSOLVER,
        repo="o/r",
        status=SessionStatus.RUNNING,
        tmux_session_name="sh_cosolver_o__r__issue7",
        workspace_dir=str(ws),
        issue_number=7,
    )
    mgr.registry.register(sess)

    seen = _patch_fake_tmux(monkeypatch)
    execute_actions(
        [AgentAction(action="close_session", session_id=sess.session_id)],
        mgr,
        "runner.py",
        dry_run=False,
    )

    assert seen.get("docker") == "deadbeefc0ntainer"
    assert seen.get("killed") == sess.tmux_session_name
    assert mgr.registry.get_by_id(sess.session_id).status == SessionStatus.STOPPED

    # No container.id recorded → still stops cleanly (no docker call, no raise).
    ws2 = tmp_path / "close2"
    ws2.mkdir()
    s2 = AgentSession(
        session_id="s2",
        role=AgentRole.COSOLVER,
        repo="o/r",
        status=SessionStatus.RUNNING,
        tmux_session_name="s2",
        workspace_dir=str(ws2),
    )
    mgr.registry.register(s2)
    seen2 = _patch_fake_tmux(monkeypatch)
    execute_actions(
        [AgentAction(action="close_session", session_id="s2")],
        mgr,
        "runner.py",
        dry_run=False,
    )
    assert "docker" not in seen2
    assert mgr.registry.get_by_id("s2").status == SessionStatus.STOPPED


def test_update_status_action(tmp_path):
    mgr = _mgr(tmp_path)
    sess = AgentSession(
        session_id="s1", role=AgentRole.COSOLVER, repo="o/r", status=SessionStatus.RUNNING
    )
    mgr.registry.register(sess)

    execute_actions(
        [AgentAction(action="update_status", session_id="s1", payload={"status": "idle"})],
        mgr,
        "runner.py",
        dry_run=False,
    )
    assert mgr.registry.get_by_id("s1").status == SessionStatus.IDLE

    # Unknown status is a no-op (logged, not raised) and leaves state unchanged.
    execute_actions(
        [AgentAction(action="update_status", session_id="s1", payload={"status": "bogus"})],
        mgr,
        "runner.py",
        dry_run=False,
    )
    assert mgr.registry.get_by_id("s1").status == SessionStatus.IDLE


def test_message_coadvisor_action(tmp_path, monkeypatch):
    mgr = _mgr(tmp_path)
    co_ws = tmp_path / "co"
    src_ws = tmp_path / "src"
    co_ws.mkdir()
    src_ws.mkdir()
    coad = AgentSession(
        session_id="coad",
        role=AgentRole.COADVISOR,
        repo="o/r",
        status=SessionStatus.RUNNING,
        tmux_session_name="coad",
        workspace_dir=str(co_ws),
    )
    src = AgentSession(
        session_id="cos",
        role=AgentRole.COSOLVER,
        repo="o/r",
        status=SessionStatus.RUNNING,
        tmux_session_name="cos",
        workspace_dir=str(src_ws),
    )
    mgr.registry.register(coad)
    mgr.registry.register(src)

    _patch_fake_tmux(monkeypatch)
    execute_actions(
        [
            AgentAction(
                action="message_coadvisor",
                session_id="cos",
                payload={"message": "done: summary"},
            )
        ],
        mgr,
        "runner.py",
        dry_run=False,
    )

    inbox = list((co_ws / "inbox").glob("trigger_*.json"))
    assert len(inbox) == 1
    body = json.loads(inbox[0].read_text())
    assert body.get("body") == "done: summary"
    assert body.get("kind") == "cosolver_notification"


def test_message_cosolver_action(tmp_path, monkeypatch):
    mgr = _mgr(tmp_path)
    cos_ws = tmp_path / "coswork"
    co_ws = tmp_path / "co2"
    cos_ws.mkdir()
    co_ws.mkdir()
    coad = AgentSession(
        session_id="coad2",
        role=AgentRole.COADVISOR,
        repo="o/r",
        status=SessionStatus.RUNNING,
        tmux_session_name="coad2",
        workspace_dir=str(co_ws),
    )
    cos = AgentSession(
        session_id="cos2",
        role=AgentRole.COSOLVER,
        repo="o/r",
        status=SessionStatus.RUNNING,
        tmux_session_name="cos2",
        workspace_dir=str(cos_ws),
        issue_number=42,
    )
    mgr.registry.register(coad)
    mgr.registry.register(cos)

    _patch_fake_tmux(monkeypatch)
    execute_actions(
        [
            AgentAction(
                action="message_cosolver",
                session_id="coad2",
                payload={
                    "message": "status?",
                    "issue_url": "https://github.com/o/r/issues/42",
                },
            )
        ],
        mgr,
        "runner.py",
        dry_run=False,
    )

    inbox = list((cos_ws / "inbox").glob("trigger_*.json"))
    assert len(inbox) == 1
    body = json.loads(inbox[0].read_text())
    assert body.get("body") == "status?"
    assert body.get("kind") == "coadvisor_notification"


def test_crash_notifies_coadvisor(tmp_path, monkeypatch):
    mgr = _mgr(tmp_path)
    co_ws = tmp_path / "co-crash"
    cos_ws = tmp_path / "cos-crash"
    co_ws.mkdir()
    cos_ws.mkdir()
    coad = AgentSession(
        session_id="coadC",
        role=AgentRole.COADVISOR,
        repo="o/r",
        status=SessionStatus.RUNNING,
        tmux_session_name="coadC",
        workspace_dir=str(co_ws),
    )
    (cos_ws / "runner.log").write_text("setting up...\nboom: Traceback (most recent call last)\n")
    (cos_ws / "status.json").write_text(json.dumps({"status": "crashed"}))
    cos = AgentSession(
        session_id="cosC",
        role=AgentRole.COSOLVER,
        repo="o/r",
        status=SessionStatus.RUNNING,
        tmux_session_name="cosC",
        workspace_dir=str(cos_ws),
        issue_number=16,
    )
    mgr.registry.register(coad)
    mgr.registry.register(cos)

    # Both panes remain alive; the launcher holds the crashed cosolver pane open
    # for debugging, so status.json must drive detection and notification.
    monkeypatch.setattr(sm, "tmux_session_exists", lambda name: True)
    monkeypatch.setattr(sm, "tmux_send_keys", lambda name, keys: None)

    crashed = mgr.registry.reconcile_tmux()
    assert [s.session_id for s in crashed] == ["cosC"]
    assert mgr.registry.get_by_id("cosC").status == SessionStatus.CRASHED
    assert mgr.registry.get_by_id("coadC").status == SessionStatus.RUNNING

    mgr.notify_coadvisor_of_crashes(crashed)
    inbox = list((co_ws / "inbox").glob("trigger_*.json"))
    assert len(inbox) == 1
    body = json.loads(inbox[0].read_text())
    assert body.get("kind") == "session_crashed"
    assert body.get("number") == 16
    assert "crashed mid-task" in (body.get("body") or "")
    assert "boom: Traceback" in (body.get("body") or "")

    # Already-CRASHED session is not re-reported on the next reconcile.
    assert mgr.registry.reconcile_tmux() == []

    # Notifying about a crashed coadvisor is a no-op (no one to notify, no raise).
    dead_coad = AgentSession(
        session_id="coadX", role=AgentRole.COADVISOR, repo="o/r", status=SessionStatus.CRASHED
    )
    mgr.notify_coadvisor_of_crashes([dead_coad])


def test_handle_issue_closed(tmp_path, monkeypatch):
    mgr = _mgr(tmp_path)
    co_ws = tmp_path / "co-closed"
    cos_ws = tmp_path / "cos-closed"
    co_ws.mkdir()
    cos_ws.mkdir()
    coad = AgentSession(
        session_id="coadZ",
        role=AgentRole.COADVISOR,
        repo="o/r",
        status=SessionStatus.RUNNING,
        tmux_session_name="coadZ",
        workspace_dir=str(co_ws),
    )
    (cos_ws / "container.id").write_text("cccontainer\n")
    cos = AgentSession(
        session_id="cosZ",
        role=AgentRole.COSOLVER,
        repo="o/r",
        status=SessionStatus.RUNNING,
        tmux_session_name="cosZ",
        workspace_dir=str(cos_ws),
        issue_number=16,
        identity="FishSpeciationLiteratureAgent",
    )
    mgr.registry.register(coad)
    mgr.registry.register(cos)

    seen = _patch_fake_tmux(monkeypatch)
    ret = mgr.handle_issue_closed("o/r", 16, "https://github.com/o/r/issues/16")

    assert ret is True
    assert seen.get("docker") == "cccontainer"
    assert seen.get("killed") == "cosZ"
    assert mgr.registry.get_by_id("cosZ").status == SessionStatus.STOPPED
    inbox = list((co_ws / "inbox").glob("trigger_*.json"))
    assert len(inbox) == 1
    body = json.loads(inbox[0].read_text())
    assert body.get("kind") == "issue_closed"
    assert body.get("number") == 16
    assert "FishSpeciationLiteratureAgent" in (body.get("body") or "")

    # No cosolver for the Issue → no-op, returns False, no notification/raise.
    assert mgr.handle_issue_closed("o/r", 999) is False


def test_resume_stopped_cosolver_after_explicit_operator_stop(tmp_path, monkeypatch):
    from sciencehands.app import control

    monkeypatch.setenv(control.CONTROL_DIR_ENV, str(tmp_path / "control"))
    mgr = _mgr(tmp_path)
    sid = "sh_cosolver_o__r__issue16"
    # A prior cosolver for issue 16 that was killed (STOPPED), with an Identity.
    prior = AgentSession(
        session_id=sid,
        role=AgentRole.COSOLVER,
        repo="o/r",
        status=SessionStatus.STOPPED,
        tmux_session_name=sid,
        issue_number=16,
        identity="FishSpeciationLiteratureAgent",
        identity_class="literature_agent",
    )
    mgr.registry.register(prior)
    control.record_stopped("o/r", [sid])

    # New task on the SAME issue, delegated WITHOUT an identity.
    t = Trigger(
        kind="cosolver_task", url="", title="x", body="rerun the deep research",
        actor="jdwillard19", key="k1", repo="o/r", number=16,
    )
    d = mgr.route_to_cosolver(t)
    assert not d.rejected_reason and len(d.targets) == 1
    tgt = d.targets[0]
    assert tgt.action == "create_and_send"
    assert tgt.session.session_id == sid
    assert tgt.session is prior
    assert tgt.session.identity == "FishSpeciationLiteratureAgent"
    assert tgt.session.status == SessionStatus.STOPPED

    # A brand-new Issue (no prior record) still creates a fresh cosolver.
    t2 = Trigger(
        kind="cosolver_task", url="", title="x", body="new work",
        actor="a", key="k2", repo="o/r", number=99,
    )
    d2 = mgr.route_to_cosolver(t2, identity="NewAgent", identity_class="literature_agent")
    assert d2.targets[0].action == "create_and_send"
    assert d2.targets[0].session.session_id.endswith("issue99")
    assert d2.targets[0].session.identity == "NewAgent"

    # An explicit new identity on resume overrides the prior one.
    prior.status = SessionStatus.CRASHED
    d3 = mgr.route_to_cosolver(t, identity="RenamedAgent")
    assert d3.targets[0].session is prior
    assert d3.targets[0].session.identity == "RenamedAgent"


def test_conversation_persistence(tmp_path, monkeypatch):
    from sciencehands.app.base_runner import _conversation_persistence

    for k in ("SCIENCEHANDS_PERSIST_CONVERSATIONS", "OH_CONVERSATIONS_PATH", "OH_SECRET_KEY"):
        monkeypatch.setenv(k, "")
        monkeypatch.delenv(k, raising=False)

    ws = tmp_path / "persist1"
    ws.mkdir()
    ws2 = tmp_path / "persist2"
    ws2.mkdir()
    skey = "sh_cosolver_o__r__issue163"

    # Disabled → no-op, preserves the old (fresh-conversation) behavior.
    monkeypatch.setenv("SCIENCEHANDS_PERSIST_CONVERSATIONS", "0")
    cid, vol = _conversation_persistence(str(ws), skey)
    assert cid is None and vol is None

    # Enabled → deterministic id + host-mounted store + OH_* env set.
    monkeypatch.setenv("SCIENCEHANDS_PERSIST_CONVERSATIONS", "1")
    cid1, vol1 = _conversation_persistence(str(ws), skey)
    assert isinstance(cid1, uuid.UUID)
    assert vol1.endswith(":/sciencehands/conversations")
    assert vol1.startswith(str(ws / "agent_conversations"))
    assert os.environ.get("OH_CONVERSATIONS_PATH") == "/sciencehands/conversations"
    assert len(os.environ.get("OH_SECRET_KEY", "")) == 64
    assert (ws / "agent_conversations").is_dir()

    # Restart same session → SAME id + SAME key (so the server resumes it).
    key1 = os.environ["OH_SECRET_KEY"]
    cid2, _ = _conversation_persistence(str(ws), skey)
    assert cid2 == cid1
    assert os.environ["OH_SECRET_KEY"] == key1

    # Different session → different conversation id.
    cid3, _ = _conversation_persistence(str(ws2), "sh_cosolver_o__r__issue999")
    assert cid3 != cid1

