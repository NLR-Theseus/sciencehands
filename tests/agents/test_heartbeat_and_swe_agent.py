#!/usr/bin/env python3
"""Unit tests for the team-management heartbeat and the swe-agent role.

Pure host-level logic — no Docker, network, or LLM. Covers:
  - HeartbeatConfig.snap_hours grid behavior + load_heartbeat_config validation
  - maybe_build_heartbeat_trigger: priming, not-due, due (+ reschedule/window reset)
  - build_activity_digest (fake GitHub client) incl. error resilience
  - schedule_next_heartbeat outbox action → state reschedule (via execute_actions)
  - route_to_swe_agent creation + max_swe_agents cap enforcement
  - load_max_swe_agents default/parse/validation
  - handler + role-config wiring for the swe-agent

Usage:
    python tests/test_heartbeat_and_swe_agent.py
"""

from __future__ import annotations

import json
import tempfile
import time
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

def check(cond: bool, msg: str) -> None:
    assert cond, msg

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


def _mgr(max_swe_agents: int = 4) -> SessionManager:
    tmp = tempfile.mkdtemp(prefix="sh-hb-test-")
    reg = SessionRegistry(path=Path(tmp) / "sessions.json")
    return SessionManager(
        agent_role="coadvisor",
        registry=reg,
        max_cosolvers=6,
        max_swe_agents=max_swe_agents,
    )


def test_snap_and_validation():
    print("[snap + validation]")
    hb = HeartbeatConfig(30, 0.5, 6.0, 0.5)
    check(hb.snap_hours(0.3) == 0.5, "below min clamps to min")
    check(hb.snap_hours(0.7) == 0.5, "0.7 rounds to 0.5")
    check(hb.snap_hours(1.2) == 1.0, "1.2 rounds to 1.0")
    check(hb.snap_hours(5.9) == 6.0, "5.9 rounds to 6.0")
    check(hb.snap_hours(99) == 6.0, "above max clamps to max")
    check(hb.snap_hours("bad") == 6.0, "non-numeric falls back to max")

    # Validate invariants, not specific values (operators tweak these in-config).
    cfg, p = load_role_config("coadvisor", "default.yaml")
    loaded = load_heartbeat_config(cfg, p)
    check(loaded.first_minutes >= 0, "coadvisor heartbeat config loads")
    check(
        0 < loaded.min_hours <= loaded.max_hours, "coadvisor grid invariant 0<min<=max"
    )
    check(loaded.mode in ("dynamic", "static"), "coadvisor heartbeat_mode is valid")

    with pytest.raises(SystemExit):
        load_heartbeat_config({"heartbeat_interval_min_hours": 0}, p)
    with pytest.raises(SystemExit):
        load_heartbeat_config(
            {"heartbeat_interval_min_hours": 5, "heartbeat_interval_max_hours": 1}, p
        )
    with pytest.raises(SystemExit):
        load_heartbeat_config({"time_to_first_heartbeat_minutes": "x"}, p)


def test_maybe_build_heartbeat_trigger():
    print("[maybe_build_heartbeat_trigger]")
    cfg = HeartbeatConfig(30, 0.5, 6.0, 0.5)
    mgr = _mgr()

    # First call with empty state: primes next_at, returns None.
    state: dict = {}
    t = heartbeat.maybe_build_heartbeat_trigger(state, mgr, "o/r", cfg, gh=FakeGH())
    check(t is None, "empty state primes and returns None")
    check(state["heartbeat"]["next_at"] > time.time(), "primed next_at in the future")

    # Not due yet.
    t = heartbeat.maybe_build_heartbeat_trigger(state, mgr, "o/r", cfg, gh=FakeGH())
    check(t is None, "not due → None")

    # Force due.
    state["heartbeat"]["next_at"] = time.time() - 1
    state["heartbeat"]["window_start_at"] = time.time() - 3600
    t = heartbeat.maybe_build_heartbeat_trigger(state, mgr, "o/r", cfg, gh=FakeGH())
    check(t is not None and t.kind == "team_heartbeat", "due → team_heartbeat trigger")
    check("Repo activity since the last heartbeat" in (t.body or ""), "body has digest")
    check(
        "#42" in (t.body or "") and "abc1234" in (t.body or ""),
        "digest has issue + commit",
    )
    check(state["heartbeat"]["next_at"] > time.time(), "rescheduled to max fallback")
    check(
        abs(state["heartbeat"]["window_start_at"] - time.time()) < 5,
        "window reset to now",
    )


def test_heartbeat_body_lists_stopped_and_crashed_identity_cosolvers(tmp_path):
    mgr = _mgr()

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


def test_heartbeat_body_template_is_configurable():
    role_config, source_path = load_role_config("coadvisor", "default.yaml")
    assert role_config["heartbeat_body_template"] == "team_management_heartbeat.aa.j2"
    cfg = load_heartbeat_config(role_config, source_path)
    assert cfg.body_template == "team_management_heartbeat.aa.j2"
    body = heartbeat._build_heartbeat_body(
        _mgr(), "o/r", "No tracked repo activity.", cfg
    )
    assert body.startswith("TEAM-MANAGEMENT HEARTBEAT")

    with pytest.raises(SystemExit, match="heartbeat_body_template"):
        load_heartbeat_config(
            {"heartbeat_body_template": "../system_prompt.j2"}, source_path
        )


def test_digest_resilience():
    print("[digest resilience]")
    d = heartbeat.build_activity_digest(BoomGH(), "o/r", "2026-01-01T00:00:00+00:00")
    check("could not list" in d, "digest survives API errors (no raise)")
    d2 = heartbeat.build_activity_digest(
        FakeGH(), "bad-slug", "2026-01-01T00:00:00+00:00"
    )
    check("unavailable" in d2, "bad slug handled")


def test_schedule_action():
    print("[schedule_next_heartbeat action]")
    cfg = HeartbeatConfig(30, 0.5, 6.0, 0.5)
    state = {"heartbeat": {"next_at": time.time() + 99999}}
    action = AgentAction(action="schedule_next_heartbeat", payload={"hours": 1.3})
    execute_actions(
        [action], _mgr(), "runner.py", dry_run=True, state=state, heartbeat_cfg=cfg
    )
    expected = time.time() + 1.5 * 3600
    check(
        abs(state["heartbeat"]["next_at"] - expected) < 10,
        "1.3h snapped to 1.5h and scheduled",
    )

    # Missing context must not raise.
    execute_actions([action], _mgr(), "runner.py", dry_run=True)
    check(True, "schedule action with no heartbeat context is a no-op (no raise)")


def test_route_to_swe_agent_and_cap():
    print("[route_to_swe_agent + cap]")
    mgr = _mgr(max_swe_agents=2)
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
    check(not d.rejected_reason and d.targets, "first swe-agent allowed")
    sess = d.targets[0].session
    check(sess.role == AgentRole.SWE_AGENT, "session role is swe-agent")
    check(
        sess.session_id.startswith("sh_swe_o__r__"), "ephemeral swe session id scheme"
    )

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
    check(bool(d2.rejected_reason), "cap reached → rejected")


def test_max_swe_agents_loader():
    print("[load_max_swe_agents]")
    _, p = load_role_config("coadvisor", "default.yaml")
    check(load_max_swe_agents({"max_swe_agents": 0}, p) == 0, "0 allowed (disable)")
    with pytest.raises(SystemExit):
        load_max_swe_agents({"max_swe_agents": "x"}, p)
    with pytest.raises(SystemExit):
        load_max_swe_agents({"max_swe_agents": -1}, p)


def test_static_mode():
    print("[static heartbeat mode]")
    from pathlib import Path

    p = Path("x")
    cfg = load_heartbeat_config(
        {
            "heartbeat_mode": "static",
            "heartbeat_static_interval_hours": 3.0,
            "time_to_first_heartbeat_minutes": 1,
        },
        p,
    )
    check(cfg.is_static, "mode parsed as static")
    check(cfg.fallback_interval_hours() == 3.0, "fallback interval = static interval")

    # A static beat reschedules at the fixed interval (~3h), not max_hours.
    mgr = _mgr()
    state = {
        "heartbeat": {"next_at": time.time() - 1, "window_start_at": time.time() - 60}
    }
    t = heartbeat.maybe_build_heartbeat_trigger(state, mgr, "o/r", cfg, gh=FakeGH())
    check(t is not None, "static beat fires")
    check(
        abs(state["heartbeat"]["next_at"] - (time.time() + 3.0 * 3600)) < 10,
        "rescheduled at the static interval",
    )

    # apply_next_heartbeat is a no-op in static mode (cadence is daemon-controlled).
    before = state["heartbeat"]["next_at"]
    ret = heartbeat.apply_next_heartbeat(state, cfg, 0.5)
    check(ret is None, "apply_next_heartbeat returns None in static mode")
    check(state["heartbeat"]["next_at"] == before, "next_at unchanged in static mode")

    with pytest.raises(SystemExit):
        load_heartbeat_config({"heartbeat_mode": "weird"}, p)
    with pytest.raises(SystemExit):
        load_heartbeat_config({"heartbeat_static_interval_hours": 0}, p)


def test_wiring():
    print("[wiring]")
    from sciencehands import handlers

    handlers._load_handlers()
    check(
        "delegate_to_swe_agent" in handlers.HANDLERS,
        "delegate_to_swe_agent handler registered",
    )
    check(
        "schedule_next_heartbeat" in handlers.HANDLERS,
        "schedule_next_heartbeat handler registered",
    )
    swe_cfg, _ = load_role_config("swe-agent", "default.yaml")
    check(swe_cfg.get("role") == "swe-agent", "swe-agent role config loads")
    check(
        "default" in swe_cfg and "default_no_docker" in swe_cfg,
        "swe-agent has both profiles",
    )


def _fake_tmux(monkeypatched: dict):
    """Patch session_manager tmux side-effects so the outbox action layer can be
    driven without a real tmux server. Returns a restore() callable."""
    saved = {
        "exists": sm.tmux_session_exists,
        "send": sm.tmux_send_keys,
        "kill": sm.tmux_kill_session,
        "docker": sm.docker_stop_container,
        "runner": sm.session_runner_alive,
        "containers": sm.session_container_ids,
    }
    sm.tmux_session_exists = lambda name: True
    sm.tmux_send_keys = lambda name, keys: None
    sm.tmux_kill_session = lambda name: monkeypatched.__setitem__("killed", name)
    sm.docker_stop_container = lambda cid: monkeypatched.__setitem__("docker", cid)
    sm.session_runner_alive = lambda session: False
    def containers(session):
        recorded = Path(session.workspace_dir) / "container.id"
        if recorded.exists():
            cid = recorded.read_text().strip()
            if monkeypatched.get("docker") != cid:
                return [cid]
        return []
    sm.session_container_ids = containers

    def restore():
        sm.tmux_session_exists = saved["exists"]
        sm.tmux_send_keys = saved["send"]
        sm.tmux_kill_session = saved["kill"]
        sm.docker_stop_container = saved["docker"]
        sm.session_runner_alive = saved["runner"]
        sm.session_container_ids = saved["containers"]

    return restore


def test_close_session_action():
    print("[close_session action]")
    mgr = _mgr()
    ws = tempfile.mkdtemp(prefix="sh-close-")
    # The runner records the detached container id here; stop_session must reap it.
    (Path(ws) / "container.id").write_text("deadbeefc0ntainer\n")
    sess = AgentSession(
        session_id="sh_cosolver_o__r__issue7",
        role=AgentRole.COSOLVER,
        repo="o/r",
        status=SessionStatus.RUNNING,
        tmux_session_name="sh_cosolver_o__r__issue7",
        workspace_dir=ws,
        issue_number=7,
    )
    mgr.registry.register(sess)

    seen: dict = {}
    restore = _fake_tmux(seen)
    try:
        execute_actions(
            [AgentAction(action="close_session", session_id=sess.session_id)],
            mgr,
            "runner.py",
            dry_run=False,
        )
    finally:
        restore()

    check(seen.get("docker") == "deadbeefc0ntainer", "close_session stops recorded container")
    check(seen.get("killed") == sess.tmux_session_name, "close_session kills tmux")
    check(
        mgr.registry.get_by_id(sess.session_id).status == SessionStatus.STOPPED,
        "session marked STOPPED",
    )

    # No container.id recorded → still stops cleanly (no docker call, no raise).
    ws2 = tempfile.mkdtemp(prefix="sh-close2-")
    s2 = AgentSession(
        session_id="s2",
        role=AgentRole.COSOLVER,
        repo="o/r",
        status=SessionStatus.RUNNING,
        tmux_session_name="s2",
        workspace_dir=ws2,
    )
    mgr.registry.register(s2)
    seen2: dict = {}
    restore = _fake_tmux(seen2)
    try:
        execute_actions(
            [AgentAction(action="close_session", session_id="s2")],
            mgr,
            "runner.py",
            dry_run=False,
        )
    finally:
        restore()
    check("docker" not in seen2, "no container.id → no docker stop attempted")
    check(mgr.registry.get_by_id("s2").status == SessionStatus.STOPPED, "still STOPPED")


def test_update_status_action():
    print("[update_status action]")
    mgr = _mgr()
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
    check(mgr.registry.get_by_id("s1").status == SessionStatus.IDLE, "status → idle")

    # Unknown status is a no-op (logged, not raised) and leaves state unchanged.
    execute_actions(
        [AgentAction(action="update_status", session_id="s1", payload={"status": "bogus"})],
        mgr,
        "runner.py",
        dry_run=False,
    )
    check(
        mgr.registry.get_by_id("s1").status == SessionStatus.IDLE,
        "unknown status leaves state unchanged",
    )


def test_message_coadvisor_action():
    print("[message_coadvisor action]")
    mgr = _mgr()
    co_ws = tempfile.mkdtemp(prefix="sh-co-")
    coad = AgentSession(
        session_id="coad",
        role=AgentRole.COADVISOR,
        repo="o/r",
        status=SessionStatus.RUNNING,
        tmux_session_name="coad",
        workspace_dir=co_ws,
    )
    src = AgentSession(
        session_id="cos",
        role=AgentRole.COSOLVER,
        repo="o/r",
        status=SessionStatus.RUNNING,
        tmux_session_name="cos",
        workspace_dir=tempfile.mkdtemp(prefix="sh-src-"),
    )
    mgr.registry.register(coad)
    mgr.registry.register(src)

    restore = _fake_tmux({})
    try:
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
    finally:
        restore()

    inbox = list((Path(co_ws) / "inbox").glob("trigger_*.json"))
    check(len(inbox) == 1, "coadvisor received exactly one inbox trigger")
    body = json.loads(inbox[0].read_text())
    check(body.get("body") == "done: summary", "message body delivered")
    check(body.get("kind") == "cosolver_notification", "delivered as cosolver_notification")


def test_message_cosolver_action():
    print("[message_cosolver action]")
    mgr = _mgr()
    cos_ws = tempfile.mkdtemp(prefix="sh-coswork-")
    coad = AgentSession(
        session_id="coad2",
        role=AgentRole.COADVISOR,
        repo="o/r",
        status=SessionStatus.RUNNING,
        tmux_session_name="coad2",
        workspace_dir=tempfile.mkdtemp(prefix="sh-co2-"),
    )
    cos = AgentSession(
        session_id="cos2",
        role=AgentRole.COSOLVER,
        repo="o/r",
        status=SessionStatus.RUNNING,
        tmux_session_name="cos2",
        workspace_dir=cos_ws,
        issue_number=42,
    )
    mgr.registry.register(coad)
    mgr.registry.register(cos)

    restore = _fake_tmux({})
    try:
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
    finally:
        restore()

    inbox = list((Path(cos_ws) / "inbox").glob("trigger_*.json"))
    check(len(inbox) == 1, "issue-42 cosolver received the coadvisor message")
    body = json.loads(inbox[0].read_text())
    check(body.get("body") == "status?", "message body delivered")
    check(body.get("kind") == "coadvisor_notification", "delivered as coadvisor_notification")


def test_crash_notifies_coadvisor():
    print("[crash → coadvisor notification]")
    mgr = _mgr()
    co_ws = tempfile.mkdtemp(prefix="sh-co-crash-")
    coad = AgentSession(
        session_id="coadC",
        role=AgentRole.COADVISOR,
        repo="o/r",
        status=SessionStatus.RUNNING,
        tmux_session_name="coadC",
        workspace_dir=co_ws,
    )
    cos_ws = tempfile.mkdtemp(prefix="sh-cos-crash-")
    (Path(cos_ws) / "runner.log").write_text("setting up...\nboom: Traceback (most recent call last)\n")
    (Path(cos_ws) / "status.json").write_text(json.dumps({"status": "crashed"}))
    cos = AgentSession(
        session_id="cosC",
        role=AgentRole.COSOLVER,
        repo="o/r",
        status=SessionStatus.RUNNING,
        tmux_session_name="cosC",
        workspace_dir=cos_ws,
        issue_number=16,
    )
    mgr.registry.register(coad)
    mgr.registry.register(cos)

    saved_exists, saved_send = sm.tmux_session_exists, sm.tmux_send_keys
    # Both panes remain alive; the launcher holds the crashed cosolver pane open
    # for debugging, so status.json must drive detection and notification.
    sm.tmux_session_exists = lambda name: True
    sm.tmux_send_keys = lambda name, keys: None
    try:
        crashed = mgr.registry.reconcile_tmux()
        check([s.session_id for s in crashed] == ["cosC"], "reconcile returns the newly-crashed cosolver")
        check(
            mgr.registry.get_by_id("cosC").status == SessionStatus.CRASHED,
            "cosolver marked CRASHED",
        )
        check(
            mgr.registry.get_by_id("coadC").status == SessionStatus.RUNNING,
            "live coadvisor left untouched",
        )

        mgr.notify_coadvisor_of_crashes(crashed)
        inbox = list((Path(co_ws) / "inbox").glob("trigger_*.json"))
        check(len(inbox) == 1, "coadvisor received one crash notification")
        body = json.loads(inbox[0].read_text())
        check(body.get("kind") == "session_crashed", "kind is session_crashed")
        check(body.get("number") == 16, "carries the crashed Issue number")
        check("crashed mid-task" in (body.get("body") or ""), "body describes the crash")
        check("boom: Traceback" in (body.get("body") or ""), "body includes runner.log tail")

        # Already-CRASHED session is not re-reported on the next reconcile.
        check(mgr.registry.reconcile_tmux() == [], "already-crashed not re-reported")
    finally:
        sm.tmux_session_exists, sm.tmux_send_keys = saved_exists, saved_send

    # Notifying about a crashed coadvisor is a no-op (no one to notify, no raise).
    dead_coad = AgentSession(
        session_id="coadX", role=AgentRole.COADVISOR, repo="o/r", status=SessionStatus.CRASHED
    )
    mgr.notify_coadvisor_of_crashes([dead_coad])
    check(True, "crashed coadvisor notification is a safe no-op")


def test_handle_issue_closed():
    print("[issue closed → stop cosolver + notify]")
    mgr = _mgr()
    co_ws = tempfile.mkdtemp(prefix="sh-co-closed-")
    coad = AgentSession(
        session_id="coadZ",
        role=AgentRole.COADVISOR,
        repo="o/r",
        status=SessionStatus.RUNNING,
        tmux_session_name="coadZ",
        workspace_dir=co_ws,
    )
    cos_ws = tempfile.mkdtemp(prefix="sh-cos-closed-")
    (Path(cos_ws) / "container.id").write_text("cccontainer\n")
    cos = AgentSession(
        session_id="cosZ",
        role=AgentRole.COSOLVER,
        repo="o/r",
        status=SessionStatus.RUNNING,
        tmux_session_name="cosZ",
        workspace_dir=cos_ws,
        issue_number=16,
        identity="FishSpeciationLiteratureAgent",
    )
    mgr.registry.register(coad)
    mgr.registry.register(cos)

    seen: dict = {}
    restore = _fake_tmux(seen)
    try:
        ret = mgr.handle_issue_closed("o/r", 16, "https://github.com/o/r/issues/16")
    finally:
        restore()

    check(ret is True, "returns True when a cosolver was retired")
    check(seen.get("docker") == "cccontainer", "cosolver's container was stopped")
    check(seen.get("killed") == "cosZ", "cosolver's tmux was killed")
    check(
        mgr.registry.get_by_id("cosZ").status == SessionStatus.STOPPED,
        "cosolver marked STOPPED",
    )
    inbox = list((Path(co_ws) / "inbox").glob("trigger_*.json"))
    check(len(inbox) == 1, "coadvisor notified exactly once")
    body = json.loads(inbox[0].read_text())
    check(body.get("kind") == "issue_closed", "kind is issue_closed")
    check(body.get("number") == 16, "carries the closed Issue number")
    check(
        "FishSpeciationLiteratureAgent" in (body.get("body") or ""),
        "names the retired Identity",
    )

    # No cosolver for the Issue → no-op, returns False, no notification/raise.
    check(mgr.handle_issue_closed("o/r", 999) is False, "no cosolver → False no-op")


def test_resume_stopped_cosolver_after_explicit_operator_stop(tmp_path, monkeypatch):
    print("[resume a stopped/killed cosolver instead of spawning fresh]")
    from sciencehands.app import control

    monkeypatch.setenv(control.CONTROL_DIR_ENV, str(tmp_path / "control"))
    mgr = _mgr()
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
    check(not d.rejected_reason and len(d.targets) == 1, "resume yields one target")
    tgt = d.targets[0]
    check(tgt.action == "create_and_send", "resume (re)starts the session")
    check(tgt.session.session_id == sid, "same session id → same workspace/branch")
    check(tgt.session is prior, "reuses the existing session record, not a fresh one")
    check(
        tgt.session.identity == "FishSpeciationLiteratureAgent",
        "prior Identity carried forward when delegation omits one",
    )
    check(tgt.session.status == SessionStatus.STOPPED, "routing does not claim launch before it succeeds")

    # A brand-new Issue (no prior record) still creates a fresh cosolver.
    t2 = Trigger(
        kind="cosolver_task", url="", title="x", body="new work",
        actor="a", key="k2", repo="o/r", number=99,
    )
    d2 = mgr.route_to_cosolver(t2, identity="NewAgent", identity_class="literature_agent")
    check(d2.targets[0].action == "create_and_send", "new issue → create_and_send")
    check(d2.targets[0].session.session_id.endswith("issue99"), "fresh cosolver for new issue")
    check(d2.targets[0].session.identity == "NewAgent", "fresh cosolver uses the passed identity")

    # An explicit new identity on resume overrides the prior one.
    prior.status = SessionStatus.CRASHED
    d3 = mgr.route_to_cosolver(t, identity="RenamedAgent")
    check(d3.targets[0].session is prior, "still resumes the same record")
    check(d3.targets[0].session.identity == "RenamedAgent", "explicit identity overrides prior")


def test_conversation_persistence():
    print("[conversation persistence: resume vs cold]")
    import os
    import uuid as _uuid

    from sciencehands.app.base_runner import _conversation_persistence

    saved = {k: os.environ.get(k) for k in
             ("SCIENCEHANDS_PERSIST_CONVERSATIONS", "OH_CONVERSATIONS_PATH", "OH_SECRET_KEY")}
    try:
        ws = tempfile.mkdtemp(prefix="sh-persist-")
        skey = "sh_cosolver_o__r__issue163"

        # Disabled → no-op, preserves the old (fresh-conversation) behavior.
        os.environ["SCIENCEHANDS_PERSIST_CONVERSATIONS"] = "0"
        cid, vol = _conversation_persistence(ws, skey)
        check(cid is None and vol is None, "disabled → (None, None)")

        # Enabled → deterministic id + host-mounted store + OH_* env set.
        os.environ["SCIENCEHANDS_PERSIST_CONVERSATIONS"] = "1"
        cid1, vol1 = _conversation_persistence(ws, skey)
        check(isinstance(cid1, _uuid.UUID), "returns a UUID conversation id")
        check(vol1.endswith(":/sciencehands/conversations"), "mounts onto the server conv path")
        check(vol1.startswith(os.path.join(ws, "agent_conversations")), "host store under the session workspace")
        check(os.environ.get("OH_CONVERSATIONS_PATH") == "/sciencehands/conversations", "OH_CONVERSATIONS_PATH set")
        check(len(os.environ.get("OH_SECRET_KEY", "")) == 64, "stable 32-byte OH_SECRET_KEY set")
        check(os.path.isdir(os.path.join(ws, "agent_conversations")), "host conv dir created")

        # Restart same session → SAME id + SAME key (so the server resumes it).
        key1 = os.environ["OH_SECRET_KEY"]
        cid2, _ = _conversation_persistence(ws, skey)
        check(cid2 == cid1, "same session → same conversation id (resume, not fresh)")
        check(os.environ["OH_SECRET_KEY"] == key1, "secret key stable across restarts")

        # Different session → different conversation id.
        cid3, _ = _conversation_persistence(tempfile.mkdtemp(prefix="sh-persist2-"), "sh_cosolver_o__r__issue999")
        check(cid3 != cid1, "distinct session → distinct conversation id")
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

