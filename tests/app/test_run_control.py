"""Tests for out-of-band run control (`sciencehands pause/stop/resume`).

Covers the control file itself (modes, per-issue overrides, fail-open reads, the
pending-trigger spool) and the daemon-side reconciliation that turns a control
change into real effects on live sessions.

Hermetic: SCIENCEHANDS_CONTROL_DIR and SCIENCEHANDS_RUN_ROOT are redirected to
tmp_path and the daemon's SessionManager is faked, so nothing here touches tmux,
Docker, GitHub, the real registry, or the operator's run workspaces.
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

from sciencehands.app import control
from sciencehands.app.app import (
    _retire_closed_issues,
    _sleep_watching_control,
    _verified_resume_sessions,
    dispatch_triggers,
    reconcile_run_control,
)
from sciencehands.app.data_models import (
    AgentRole,
    AgentSession,
    RoutingDecision,
    RoutingTarget,
    SessionStatus,
    Trigger,
)
from sciencehands.app.session_manager import SessionManager

REPO = "o/r"


@pytest.fixture(autouse=True)
def control_dir(tmp_path, monkeypatch):
    monkeypatch.setenv(control.CONTROL_DIR_ENV, str(tmp_path / "control"))
    monkeypatch.setenv("SCIENCEHANDS_RUN_ROOT", str(tmp_path / "runs"))
    return tmp_path / "control"


def _session(session_id, role=AgentRole.COSOLVER, issue=None, status=SessionStatus.RUNNING):
    return AgentSession(
        session_id=session_id,
        role=role,
        repo=REPO,
        tmux_session_name=session_id,
        issue_number=issue,
        status=status,
    )


class FakeRegistry:
    def __init__(self, sessions):
        self.sessions = {s.session_id: s for s in sessions}
        self.saves = 0

    def get_by_id(self, sid):
        return self.sessions.get(sid)

    def save(self):
        self.saves += 1

    def refresh(self):
        pass


class FakeSessionManager:
    """Just the surface reconcile_run_control touches."""

    def __init__(self, sessions, main_id="sh_coadvisor_o__r"):
        self.registry = FakeRegistry(sessions)
        self.main_role = AgentRole.COADVISOR
        self.stopped = []
        self.marked = []
        self.started = []
        self._main = main_id
        self.main_role = AgentRole.COADVISOR
        self.max_cosolvers = 6
        self.max_swe_agents = 4

    check_session_capacity = SessionManager.check_session_capacity

    def stop_session(self, sid):
        self.stopped.append(sid)
        self.registry.sessions[sid].status = SessionStatus.STOPPED

    def mark_session_status(self, sid, status):
        self.marked.append((sid, status))
        self.registry.sessions[sid].status = status

    def start_session(self, session, runner_cmd):
        session.status = SessionStatus.STARTING
        self.started.append((session.session_id, runner_cmd))

    def handle_issue_closed(self, repo, issue_number, _issue_url=""):
        matching = [
            session.session_id for session in self.registry.sessions.values()
            if session.repo == repo and session.issue_number == issue_number
        ]
        control.clear_resume_record(repo, matching)
        return False

    def _main_session_id(self, repo):
        return self._main


def _reconcile(mgr, dry_run=False, **kwargs):
    return reconcile_run_control(
        repo=REPO,
        session_mgr=mgr,
        runner_script_path="/tmp/base_runner.py",
        agent_role_config="default.yaml",
        execution_environment="default",
        dry_run=dry_run,
        **kwargs,
    )


def test_control_reconciliation_leaves_other_role_sessions_alone():
    coadvisor = _session("co", role=AgentRole.COADVISOR)
    advisor = _session("advisor", role=AgentRole.SIMULATED_RESEARCH_ADVISOR)
    mgr = FakeSessionManager([coadvisor, advisor])
    control.set_mode(REPO, control.RunMode.STOPPED)
    _reconcile(mgr)
    assert mgr.stopped == ["co"]
    assert advisor.status is SessionStatus.RUNNING


# ---- control file ---------------------------------------------------------
def test_absent_control_file_reads_as_running():
    state = control.read_control(REPO)
    assert state.mode is control.RunMode.RUNNING
    assert not state.is_held()


def test_malformed_control_file_requires_recovery(control_dir):
    control_dir.mkdir(parents=True, exist_ok=True)
    control.control_path(REPO).write_text("{not json at all")
    with pytest.raises(RuntimeError, match="Cannot read run control"):
        control.read_control(REPO)


def test_unknown_mode_and_bad_issue_key_require_recovery(control_dir):
    control_dir.mkdir(parents=True, exist_ok=True)
    control.control_path(REPO).write_text(
        json.dumps(
            {"repo": REPO, "mode": "banana", "issues": {"12": "paused", "abc": "paused"}}
        )
    )
    with pytest.raises(RuntimeError, match="Invalid run-control"):
        control.read_control(REPO)


def test_concurrent_control_updates_preserve_issue_holds():
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(
            lambda issue: control.set_mode(REPO, control.RunMode.PAUSED, issue_number=issue),
            range(1, 9),
        ))
    assert control.read_control(REPO).issues == {
        issue: control.RunMode.PAUSED for issue in range(1, 9)
    }


def test_stale_control_snapshot_cannot_overwrite_new_request():
    state = control.read_control(REPO)
    control.set_mode(REPO, control.RunMode.PAUSED)
    state.mode = control.RunMode.RUNNING
    with pytest.raises(RuntimeError, match="changed concurrently"):
        control.write_control(state)
    assert control.read_control(REPO).mode is control.RunMode.PAUSED


def test_per_issue_override_beats_repo_mode():
    control.set_mode(REPO, control.RunMode.PAUSED)
    control.set_mode(REPO, control.RunMode.PAUSED, issue_number=12)
    state = control.read_control(REPO)
    assert state.effective(12) is control.RunMode.PAUSED
    assert state.effective(31) is control.RunMode.PAUSED  # inherits repo mode
    assert state.effective(None) is control.RunMode.PAUSED


def test_resuming_one_issue_removes_the_override_rather_than_pinning_it():
    control.set_mode(REPO, control.RunMode.PAUSED, issue_number=12)
    control.set_mode(REPO, control.RunMode.RUNNING, issue_number=12)
    assert control.read_control(REPO).issues == {}
    # Pinning it to "running" instead would make #12 silently ignore a later
    # repo-wide pause.
    control.set_mode(REPO, control.RunMode.PAUSED)
    assert control.read_control(REPO).effective(12) is control.RunMode.PAUSED


def test_repo_resume_clears_issue_holds():
    control.set_mode(REPO, control.RunMode.PAUSED, issue_number=12)
    control.set_mode(REPO, control.RunMode.STOPPED, issue_number=31)
    control.set_mode(REPO, control.RunMode.RUNNING)
    state = control.read_control(REPO)
    assert state.issues == {}
    assert not state.is_held(12) and not state.is_held(31)


def test_known_repos_lists_controlled_repos_and_skips_the_spool():
    control.set_mode(REPO, control.RunMode.PAUSED)
    control.spool_triggers(REPO, [{"key": "k1"}])
    assert control.known_repos() == [REPO]


# ---- spool ----------------------------------------------------------------
def test_spool_dedupes_by_key_and_drains_once():
    assert control.spool_triggers(REPO, [{"key": "a"}, {"key": "b"}]) == 2
    assert control.spool_triggers(REPO, [{"key": "b"}, {"key": "c"}]) == 1
    assert control.spool_depth(REPO) == 3
    assert [t["key"] for t in control.drain_spool(REPO)] == ["a", "b", "c"]
    assert control.spool_depth(REPO) == 0
    assert control.drain_spool(REPO) == []


# ---- reconciliation: soft hold -------------------------------------------
def test_pause_marks_sessions_without_stopping_them(capsys):
    mgr = FakeSessionManager([_session("sh_cosolver_o__r__issue12", issue=12)])
    control.set_mode(REPO, control.RunMode.PAUSED)
    _reconcile(mgr)
    # The runner performs the actual conversation.pause(); the daemon must not
    # tear anything down, or "soft" would be indistinguishable from "hard".
    assert mgr.stopped == []
    assert mgr.marked == [("sh_cosolver_o__r__issue12", SessionStatus.PAUSED)]
    assert (
        "control: pausing sh_cosolver_o__r__issue12, current lifecycle state [paused]"
        in capsys.readouterr().out
    )


def test_resume_from_pause_marks_running_again(capsys):
    sess = _session("sh_cosolver_o__r__issue12", issue=12, status=SessionStatus.PAUSED)
    mgr = FakeSessionManager([sess])
    control.set_mode(REPO, control.RunMode.RUNNING)
    _reconcile(mgr)
    assert mgr.marked == [("sh_cosolver_o__r__issue12", SessionStatus.RUNNING)]
    assert mgr.started == []  # nothing was stopped, so nothing to restart
    assert (
        "control: resumed sh_cosolver_o__r__issue12, current lifecycle state [running]"
        in capsys.readouterr().out
    )


def test_issue_hold_leaves_the_rest_of_the_repo_alone():
    mgr = FakeSessionManager(
        [
            _session("sh_coadvisor_o__r", role=AgentRole.COADVISOR),
            _session("sh_cosolver_o__r__issue12", issue=12),
            _session("sh_cosolver_o__r__issue31", issue=31),
        ]
    )
    control.set_mode(REPO, control.RunMode.PAUSED, issue_number=12)
    ctl, _ = _reconcile(mgr)
    assert mgr.marked == [("sh_cosolver_o__r__issue12", SessionStatus.PAUSED)]
    assert not ctl.is_held()  # repo-wide work continues


# ---- reconciliation: hard hold + restart ---------------------------------
def test_stop_reaps_sessions_and_records_them_for_resume(capsys):
    mgr = FakeSessionManager(
        [
            _session("sh_coadvisor_o__r", role=AgentRole.COADVISOR),
            _session("sh_cosolver_o__r__issue12", issue=12),
        ]
    )
    control.set_mode(REPO, control.RunMode.STOPPED)
    _reconcile(mgr)
    assert sorted(mgr.stopped) == ["sh_coadvisor_o__r", "sh_cosolver_o__r__issue12"]
    assert sorted(control.read_control(REPO).stopped_sessions) == sorted(mgr.stopped)
    assert (
        "control: stopped sh_coadvisor_o__r, current lifecycle state [stopped]"
        in capsys.readouterr().out
    )


def test_repeated_explicit_stop_reverifies_completed_cleanup_once():
    mgr = FakeSessionManager([_session("sh_coadvisor_o__r", role=AgentRole.COADVISOR)])
    control.set_mode(REPO, control.RunMode.STOPPED)
    _reconcile(mgr)
    mgr.stopped.clear()

    control.set_mode(REPO, control.RunMode.STOPPED)
    _reconcile(mgr)
    assert mgr.stopped == ["sh_coadvisor_o__r"]
    mgr.stopped.clear()
    _reconcile(mgr)
    assert mgr.stopped == []


def test_explicit_stop_reaps_crashed_session_and_makes_it_resumable():
    session = _session("crashed", status=SessionStatus.CRASHED)
    mgr = FakeSessionManager([session])
    control.set_mode(REPO, control.RunMode.STOPPED)
    _reconcile(mgr)
    assert mgr.stopped == ["crashed"]
    assert control.read_control(REPO).stopped_sessions == ["crashed"]
    assert control.read_control(REPO).pending_stops == []


def test_stopped_swe_requires_targeted_resume_even_after_repo_resume(capsys):
    interrupted = _session("sh_swe-agent_o__r__123", role=AgentRole.SWE_AGENT)
    completed = _session(
        "sh_swe-agent_o__r__124", role=AgentRole.SWE_AGENT, status=SessionStatus.STOPPED
    )
    mgr = FakeSessionManager([interrupted, completed])
    control.set_mode(REPO, control.RunMode.STOPPED)
    _reconcile(mgr)
    state = control.read_control(REPO)
    assert state.stopped_sessions == [interrupted.session_id]
    assert set(state.completed_stops) == {interrupted.session_id, completed.session_id}
    assert mgr.stopped == [interrupted.session_id, completed.session_id]
    mgr.stopped.clear()
    _reconcile(mgr)
    assert mgr.stopped == []
    control.set_mode(REPO, control.RunMode.RUNNING)
    _reconcile(mgr)
    assert mgr.started == []
    control.request_session_resume(REPO, interrupted.session_id)
    _reconcile(mgr)
    assert [session_id for session_id, _ in mgr.started] == [interrupted.session_id]
    assert (
        f"control: restarted {interrupted.session_id}, current lifecycle state [starting]"
        in capsys.readouterr().out
    )


def test_cosolver_resumes_obey_capacity_newest_first_and_retry_later():
    active = _session("active", status=SessionStatus.IDLE)
    pending = [_session(f"worker{i}", issue=i, status=SessionStatus.STOPPED) for i in range(1, 9)]
    for i, session in enumerate(pending):
        session.created_at = i
    mgr = FakeSessionManager([active, *pending])
    control.record_stopped(REPO, [s.session_id for s in pending])

    _reconcile(mgr)

    assert [sid for sid, _ in mgr.started] == ["worker8", "worker7", "worker6", "worker5", "worker4"]
    assert control.read_control(REPO).stopped_sessions == ["worker1", "worker2", "worker3"]
    active.status = SessionStatus.STOPPED
    _reconcile(mgr)
    assert [sid for sid, _ in mgr.started][-1] == "worker3"
    assert len(mgr.started) == 6


@pytest.mark.parametrize("limit", [0, 1])
def test_targeted_swe_resume_waits_for_capacity(limit):
    active = _session("active", role=AgentRole.SWE_AGENT, status=SessionStatus.PAUSED)
    pending = _session("pending", role=AgentRole.SWE_AGENT, status=SessionStatus.STOPPED)
    mgr = FakeSessionManager([active, pending])
    mgr.max_swe_agents = limit
    control.request_session_resume(REPO, pending.session_id)

    _reconcile(mgr)

    assert mgr.started == []
    assert control.read_control(REPO).manual_resumes == [pending.session_id]
    active.status = SessionStatus.STOPPED
    mgr.max_swe_agents = 1
    _reconcile(mgr)
    assert [sid for sid, _ in mgr.started] == [pending.session_id]


def test_stop_revokes_a_pending_manual_resume():
    control.request_session_resume(REPO, "swe")
    control.record_pending_stop(REPO, "swe", resumable=True)
    assert control.read_control(REPO).manual_resumes == []


def test_swe_resume_authorization_is_consumed_and_cannot_restart_a_later_crash(tmp_path, monkeypatch):
    from sciencehands.app import session_manager as sm

    swe = _session("swe", role=AgentRole.SWE_AGENT, status=SessionStatus.STOPPED)
    manager = _real_manager(tmp_path, swe)
    control.request_session_resume(REPO, swe.session_id)
    monkeypatch.setattr(sm, "session_is_live", lambda _: False)

    def launch(session, *_):
        session.status = SessionStatus.STARTING
        manager.registry.save()

    monkeypatch.setattr(manager, "_start_session", launch)
    _reconcile(manager)
    state = control.read_control(REPO)
    assert state.manual_resumes == state.stopped_sessions == []
    swe.status = SessionStatus.CRASHED
    manager.registry.save()
    _reconcile(manager)
    assert swe.status is SessionStatus.CRASHED


@pytest.mark.parametrize("role", [AgentRole.COSOLVER, AgentRole.SWE_AGENT])
def test_direct_session_launch_cannot_bypass_worker_limit(tmp_path, monkeypatch, role):
    from sciencehands.app import session_manager as sm

    active = _session("active", role=role, status=SessionStatus.STARTING)
    stopped = _session("stopped", role=role, status=SessionStatus.STOPPED)
    manager = _real_manager(tmp_path, active, stopped, max_cosolvers=1)
    manager.max_swe_agents = 1
    monkeypatch.setattr(manager, "_start_session", lambda *_: pytest.fail("launched over limit"))
    with pytest.raises(sm.SessionHeld, match="awaits capacity"):
        manager.start_session(stopped, "runner.py")


def test_control_reconciliation_leaves_other_daemon_role_sessions_alone():
    coadvisor = _session("sh_coadvisor_o__r", role=AgentRole.COADVISOR)
    advisor = _session(
        "sh_simulated_research_advisor_o__r",
        role=AgentRole.SIMULATED_RESEARCH_ADVISOR,
    )
    mgr = FakeSessionManager([coadvisor, advisor])
    mgr.main_role = AgentRole.SIMULATED_RESEARCH_ADVISOR
    control.set_mode(REPO, control.RunMode.STOPPED)
    _reconcile(mgr)
    assert mgr.stopped == [advisor.session_id]


def test_crashed_main_session_is_not_restarted_without_explicit_stop(tmp_path, monkeypatch):
    from sciencehands.app import session_manager as sm

    registry = sm.SessionRegistry(path=tmp_path / "sessions.json")
    manager = sm.SessionManager("coadvisor", registry=registry, max_cosolvers=2)
    session = _session(manager._main_session_id(REPO), role=AgentRole.COADVISOR, status=SessionStatus.CRASHED)
    registry.register(session)
    trigger = _trigger()

    with pytest.raises(sm.SessionHeld, match="without explicit resume eligibility"):
        manager.route_trigger(trigger)

    control.record_stopped(REPO, [session.session_id])
    session.status = SessionStatus.STOPPED
    decision = manager.route_trigger(trigger)
    assert decision.targets[0].session is session
    assert decision.targets[0].action == "create_and_send"


def test_work_blocked_on_a_crashed_session_warns_once_with_recovery_commands(
    tmp_path, monkeypatch, capsys
):
    # Without this warning the daemon only logs "replaying N queued triggers"
    # every poll, and the reason nothing starts is visible only under --debug.
    from sciencehands.app import app as daemon
    from sciencehands.app import session_manager as sm

    monkeypatch.setattr(daemon, "DEBUG", False)
    monkeypatch.setattr(daemon, "_recovery_warned", set())
    registry = sm.SessionRegistry(path=tmp_path / "sessions.json")
    manager = sm.SessionManager("coadvisor", registry=registry, max_cosolvers=2)
    session = _session(
        manager._main_session_id(REPO), role=AgentRole.COADVISOR, status=SessionStatus.CRASHED,
    )
    registry.register(session)

    for _ in range(2):  # two polls replaying the same parked trigger
        dispatch_triggers([_trigger()], manager, "runner.py", False, "default.yaml", "default")

    out = capsys.readouterr().out
    assert out.count(f"warning: {session.session_id} is crashed") == 1
    assert f"sciencehands stop --repo {REPO}\n" in out
    assert f"control: stopped {session.session_id}" in out
    assert f"sciencehands resume --repo {REPO}\n" in out
    assert [t["key"] for t in control.read_spool(REPO)] == ["k7"]


def test_recovery_commands_scope_to_the_issue_and_name_swe_sessions():
    assert control.recovery_commands(
        REPO, "sh_swe_o__r__issue3", issue_number=3, role="swe-agent",
    ) == [
        f"sciencehands stop --repo {REPO} --issue 3",
        "# Wait for the poller to log: control: stopped sh_swe_o__r__issue3",
        f"sciencehands resume --repo {REPO} --issue 3",
        f"sciencehands resume --repo {REPO} --session-id sh_swe_o__r__issue3",
    ]


def test_crashed_cosolver_is_not_replayed_by_a_new_delegation(tmp_path):
    from sciencehands.app import session_manager as sm

    registry = sm.SessionRegistry(path=tmp_path / "sessions.json")
    manager = sm.SessionManager("coadvisor", registry=registry, max_cosolvers=2)
    session = _session("sh_cosolver_o__r__issue7", issue=7, status=SessionStatus.CRASHED)
    registry.register(session)
    with pytest.raises(sm.SessionHeld, match="without explicit resume eligibility"):
        manager.route_to_cosolver(_trigger(7))


def test_spool_isolated_by_owner_role():
    control.spool_triggers(REPO, [{"key": "same", "repo": REPO}], owner_role="coadvisor")
    control.spool_triggers(
        REPO, [{"key": "same", "repo": REPO}], owner_role="simulated_research_advisor"
    )
    assert len(control.read_spool(REPO, owner_role="coadvisor")) == 1
    assert len(control.read_spool(REPO, owner_role="simulated_research_advisor")) == 1
    control.acknowledge_spool(REPO, ["same"], owner_role="coadvisor")
    assert control.read_spool(REPO, owner_role="coadvisor") == []
    assert len(control.read_spool(REPO, owner_role="simulated_research_advisor")) == 1


def test_spooled_trigger_survives_ordinary_session_start_failure(tmp_path, monkeypatch):
    from sciencehands.app import session_manager as sm

    registry = sm.SessionRegistry(path=tmp_path / "sessions.json")
    manager = sm.SessionManager("coadvisor", registry=registry, max_cosolvers=2)
    trigger = _trigger()
    control.spool_triggers(
        REPO, [sm.trigger_to_dict(trigger)], owner_role="coadvisor",
    )

    def fail_start(*_args, **_kwargs):
        raise OSError("injected ordinary launch failure")

    monkeypatch.setattr(manager, "start_session", fail_start)
    with pytest.raises(OSError, match="injected ordinary launch failure"):
        dispatch_triggers(
            [trigger], manager, "/tmp/base_runner.py", False,
            "default.yaml", "default",
        )

    pending = control.read_spool(REPO, owner_role="coadvisor")
    assert [item["key"] for item in pending] == [trigger.key]


def test_missing_tmux_queues_to_inbox_without_duplicate_spool_retry(tmp_path, monkeypatch):
    from sciencehands.app import session_manager as sm

    registry = sm.SessionRegistry(path=tmp_path / "sessions.json")
    manager = sm.SessionManager("coadvisor", registry=registry, max_cosolvers=2)
    session = _session(manager._main_session_id(REPO), role=AgentRole.COADVISOR)
    session.workspace_dir = str(tmp_path / session.session_id)
    (tmp_path / session.session_id).mkdir()
    registry.register(session)
    monkeypatch.setattr(sm, "tmux_session_exists", lambda _name: False)
    trigger = _trigger()
    control.spool_triggers(REPO, [sm.trigger_to_dict(trigger)])

    dispatch_triggers(
        [trigger], manager, "/tmp/base_runner.py", False, "default.yaml", "default",
    )

    inbox_files = list((tmp_path / session.session_id / "inbox").glob("trigger_*.json"))
    assert len(inbox_files) == 1
    assert control.spool_depth(REPO) == 0
    assert registry.get_by_id(session.session_id).status is SessionStatus.CRASHED


def test_resume_restarts_only_what_control_stopped(tmp_path):
    stopped_by_us = _session("sh_cosolver_o__r__issue12", issue=12)
    stopped_by_human = _session(
        "sh_cosolver_o__r__issue31", issue=31, status=SessionStatus.STOPPED
    )
    mgr = FakeSessionManager([stopped_by_us, stopped_by_human])

    control.set_mode(REPO, control.RunMode.STOPPED)
    _reconcile(mgr)
    mgr.started.clear()

    control.set_mode(REPO, control.RunMode.RUNNING)
    _reconcile(mgr)

    started = [sid for sid, _ in mgr.started]
    assert started == ["sh_cosolver_o__r__issue12"]
    trigger_file = tmp_path / "runs" / stopped_by_us.session_id / "initial_trigger.json"
    trigger = json.loads(trigger_file.read_text())
    assert trigger["kind"] == "resumed"
    assert trigger["repo"] == REPO
    assert trigger["number"] == 12
    from sciencehands.app.base_runner import build_GitHub_trigger_prompt
    from sciencehands.app.session_manager import trigger_from_dict

    prompt = build_GitHub_trigger_prompt(trigger_from_dict(trigger), "issue context")
    assert "NEW container" in prompt
    assert "conversation was not reset" in prompt
    # A session stopped some other way (an operator's `sciencehands stop`, closed
    # issue) is not ours to bring back.
    assert "sh_cosolver_o__r__issue31" not in started
    assert control.read_control(REPO).stopped_sessions == []


def test_restart_command_carries_the_issue_number():
    mgr = FakeSessionManager([_session("sh_cosolver_o__r__issue12", issue=12)])
    control.set_mode(REPO, control.RunMode.STOPPED)
    _reconcile(mgr)
    control.set_mode(REPO, control.RunMode.RUNNING)
    _reconcile(mgr)
    (_, cmd), = mgr.started
    # Without this the restarted runner cannot resolve `pause --issue 12`.
    assert "--issue-number 12" in cmd


@pytest.mark.parametrize(
    ("role", "is_main"),
    [
        (AgentRole.COSOLVER, False),
        (AgentRole.COADVISOR, True),
        (AgentRole.COSOLVER, True),
        (AgentRole.SIMULATED_RESEARCH_ADVISOR, True),
    ],
)
def test_restart_only_passes_daemon_role_config_to_main_session(role, is_main):
    session = _session("session", role=role, issue=None if is_main else 12)
    mgr = FakeSessionManager([session], main_id="session" if is_main else "main")
    if role is AgentRole.SIMULATED_RESEARCH_ADVISOR:
        mgr.main_role = role
    control.set_mode(REPO, control.RunMode.STOPPED)
    _reconcile(mgr)
    control.set_mode(REPO, control.RunMode.RUNNING)
    _reconcile(mgr)

    (_, cmd), = mgr.started
    assert ("--agent-role-config default.yaml" in cmd) is is_main
    assert ("--is-main-role" in cmd) is is_main


def test_restart_drops_sessions_that_left_the_registry():
    mgr = FakeSessionManager([])
    control.record_stopped(REPO, ["sh_cosolver_o__r__issue99"])
    _reconcile(mgr)
    assert control.read_control(REPO).stopped_sessions == []


def test_dry_run_touches_nothing():
    mgr = FakeSessionManager([_session("sh_cosolver_o__r__issue12", issue=12)])
    control.set_mode(REPO, control.RunMode.STOPPED)
    _reconcile(mgr, dry_run=True)
    assert mgr.stopped == [] and mgr.marked == [] and mgr.started == []


# ---- spool replay ---------------------------------------------------------
def test_pause_does_not_replace_pending_startup_with_paused_status():
    session = _session("starting", status=SessionStatus.STARTING)
    manager = FakeSessionManager([session])
    control.set_mode(REPO, control.RunMode.PAUSED)
    state, _ = _reconcile(manager)
    assert state.is_held()
    assert session.status is SessionStatus.STARTING


def test_resume_reads_spooled_work_without_acknowledging_it_before_dispatch(capsys):
    mgr = FakeSessionManager([])
    control.set_mode(REPO, control.RunMode.PAUSED)
    control.spool_triggers(
        REPO,
        [
            {"kind": "issue", "key": "k12", "repo": REPO, "number": 12, "url": "", "title": "t"},
            {"kind": "issue", "key": "k31", "repo": REPO, "number": 31, "url": "", "title": "t"},
        ],
    )
    # Lift the repo-wide hold but keep #12 held.
    control.set_mode(REPO, control.RunMode.RUNNING)
    control.set_mode(REPO, control.RunMode.PAUSED, issue_number=12)

    _, replay = _reconcile(mgr)
    assert [t.number for t in replay] == [12, 31]
    assert control.spool_depth(REPO) == 2
    assert (
        "control: replaying 2 queued triggers, current lifecycle state [running]"
        in capsys.readouterr().out
    )


def test_nothing_is_replayed_while_still_held():
    mgr = FakeSessionManager([])
    control.set_mode(REPO, control.RunMode.PAUSED)
    control.spool_triggers(REPO, [{"kind": "issue", "key": "k", "repo": REPO, "number": 1}])
    _, replay = _reconcile(mgr)
    assert replay == []
    assert control.spool_depth(REPO) == 1


# ---- dispatch guard -------------------------------------------------------
class _RouteOnlySessionManager(FakeSessionManager):
    def __init__(self, target_session, action):
        super().__init__([target_session])
        self._target = target_session
        self._action = action

    def route_trigger(self, trigger):
        return RoutingDecision(
            targets=[
                RoutingTarget(session=self._target, trigger=trigger, action=self._action)
            ]
        )

    def send_message_to_session(self, session, trigger):
        self.marked.append(("sent", trigger.key))


def _trigger(number=7):
    return Trigger(
        kind="issue",
        url="",
        title="t",
        body=None,
        actor=None,
        key=f"k{number}",
        repo=REPO,
        number=number,
    )


@pytest.mark.parametrize(
    ("role", "is_main"),
    [
        (AgentRole.COSOLVER, False),
        (AgentRole.SWE_AGENT, False),
        (AgentRole.COADVISOR, True),
        (AgentRole.COSOLVER, True),
        (AgentRole.SIMULATED_RESEARCH_ADVISOR, True),
    ],
)
def test_dispatch_only_passes_daemon_role_config_to_main_session(role, is_main):
    session_id = "sh_coadvisor_o__r" if is_main else "delegated"
    mgr = _RouteOnlySessionManager(
        _session(session_id, role=role, issue=None if is_main else 7),
        "create_and_send",
    )
    dispatch_triggers(
        triggers=[_trigger()],
        session_mgr=mgr,
        runner_script_path="/tmp/base_runner.py",
        dry_run=False,
        agent_role_config="custom.yaml",
        execution_environment="default",
    )

    (_, cmd), = mgr.started
    assert ("--agent-role-config custom.yaml" in cmd) is is_main
    assert ("--is-main-role" in cmd) is is_main


def test_held_repo_spools_instead_of_starting_a_session():
    mgr = _RouteOnlySessionManager(_session("sh_cosolver_o__r__issue7", issue=7), "create_and_send")
    control.set_mode(REPO, control.RunMode.PAUSED)
    dispatch_triggers(
        triggers=[_trigger()],
        session_mgr=mgr,
        runner_script_path="/tmp/base_runner.py",
        dry_run=False,
        agent_role_config="default.yaml",
        execution_environment="default",
        control_state=control.read_control(REPO),
    )
    assert mgr.started == []
    assert control.spool_depth(REPO) == 1


def test_held_repo_still_delivers_to_an_existing_session_inbox():
    mgr = _RouteOnlySessionManager(_session("sh_coadvisor_o__r", role=AgentRole.COADVISOR), "send")
    control.set_mode(REPO, control.RunMode.PAUSED)
    dispatch_triggers(
        triggers=[_trigger()],
        session_mgr=mgr,
        runner_script_path="/tmp/base_runner.py",
        dry_run=False,
        agent_role_config="default.yaml",
        execution_environment="default",
        control_state=control.read_control(REPO),
    )
    # "Keep polling, queue it": work still reaches the inbox; the *runner* is
    # what declines to act on it until resume.
    assert mgr.marked == [("sent", "k7")]
    assert control.spool_depth(REPO) == 0


# ---- responsiveness -------------------------------------------------------
def test_sleep_returns_early_when_control_changes():
    baseline = control.read_control(REPO)
    control.set_mode(REPO, control.RunMode.PAUSED)
    started = time.time()
    _sleep_watching_control(REPO, 30, baseline)
    assert time.time() - started < 5  # woke on the change, not after 30s


def test_sleep_runs_the_full_interval_when_nothing_changes():
    baseline = control.read_control(REPO)
    started = time.time()
    _sleep_watching_control(REPO, 2, baseline)
    assert time.time() - started >= 1.9


# ---- console script -------------------------------------------------------
def test_console_script_entry_point_resolves():
    """`[project.scripts]` must name a real callable.

    A typo there produces a `sciencehands` command that fails only at runtime,
    after an install — and nothing else in the suite would notice. Resolved from
    pyproject rather than importlib.metadata so this holds in a checkout that has
    not been reinstalled.
    """
    import importlib
    import tomllib
    from pathlib import Path

    pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
    scripts = tomllib.loads(pyproject.read_text())["project"]["scripts"]
    assert scripts["sciencehands"] == "sciencehands.cli:main"

    module_name, _, attr = scripts["sciencehands"].partition(":")
    assert callable(getattr(importlib.import_module(module_name), attr))


def test_cli_parses_every_documented_invocation(monkeypatch, capsys):
    from sciencehands import cli

    for argv in (
        ["pause", "--repo", REPO],
        ["pause", "--repo", REPO, "--issue", "12", "--note", "why"],
        ["stop", "--repo", REPO],
        ["resume", "--repo", REPO, "--issue", "12"],
        ["status", "--repo", REPO],
    ):
        monkeypatch.setattr("sys.argv", ["sciencehands", *argv])
        assert cli.main() == 0
    capsys.readouterr()


def test_cli_uses_last_active_repo_and_explicit_repo_changes_it(monkeypatch, capsys):
    from sciencehands import cli

    control.set_mode("o/one", control.RunMode.PAUSED)
    control.set_mode("o/two", control.RunMode.PAUSED)
    control.remember_repo("o/one")
    monkeypatch.setattr("sys.argv", ["sciencehands", "status"])
    assert cli.main() == 0
    assert "repo:  o/one" in capsys.readouterr().out
    monkeypatch.setattr("sys.argv", ["sciencehands", "status", "--repo", "o/two"])
    assert cli.main() == 0
    monkeypatch.setattr("sys.argv", ["sciencehands", "status"])
    assert cli.main() == 0
    assert "repo:  o/two" in capsys.readouterr().out


def test_last_active_repo_is_independent_of_control_file_updates(monkeypatch):
    from sciencehands import cli

    control.remember_repo("o/one")
    control.set_mode("o/two", control.RunMode.PAUSED)
    assert cli._resolve_repo(None) == "o/one"


def test_daemon_start_records_normalized_repo(monkeypatch, tmp_path):
    from sciencehands.app import app

    class ReachedPollLoop(Exception):
        pass

    monkeypatch.setenv("SCIENCEHANDS_GITHUB_HOST", "github.com")
    monkeypatch.setenv("SCIENCEHANDS_RUN_ROOT", str(tmp_path / "runs"))
    monkeypatch.setattr("sys.argv", [
        "sciencehands", "--repo", "https://github.com/o/two.git", "--backfill", "--dry-run",
    ])
    monkeypatch.setattr(app, "_maybe_auto_install_team", lambda **kwargs: None)
    monkeypatch.setattr(app, "setup_github_auth", lambda repo: ("token", None))
    monkeypatch.setattr(app, "load_role_config", lambda *args: ({}, "test.yaml"))
    monkeypatch.setattr(app, "require_max_cosolvers", lambda *args: 1)
    monkeypatch.setattr(app, "load_max_swe_agents", lambda *args: 0)
    monkeypatch.setattr(app, "load_transcripts_enabled", lambda *args: False)
    monkeypatch.setattr(app, "load_heartbeat_config", lambda *args: SimpleNamespace())
    monkeypatch.setattr(app, "team_management_enabled_for_run", lambda *args: False)
    monkeypatch.setattr(app, "SessionRegistry", lambda **kwargs: SimpleNamespace(
        refresh=lambda: None, reconcile_tmux=lambda **kwargs: None,
    ))
    monkeypatch.setattr(app, "SessionManager", lambda **kwargs: SimpleNamespace(
        main_role=AgentRole.COADVISOR, get_session_status_report=lambda: "",
    ))
    monkeypatch.setattr(app, "GitHubClient", lambda **kwargs: object())
    monkeypatch.setattr(app, "get_self_login", lambda gh: "bot")
    def read_until_started(repo):
        if control.last_active_repo() == "o/two":
            raise ReachedPollLoop()
        return control.ControlState(repo=repo)
    monkeypatch.setattr(control, "read_control", read_until_started)
    with pytest.raises(ReachedPollLoop):
        app.main()
    assert control.last_active_repo() == "o/two"


def test_legacy_repos_default_to_most_recent_control_file(monkeypatch):
    from sciencehands import cli

    control.set_mode("o/one", control.RunMode.PAUSED)
    control.set_mode("o/two", control.RunMode.PAUSED)
    assert cli._resolve_repo(None) == "o/two"


def test_corrupt_last_active_repo_requires_explicit_selection(monkeypatch):
    from sciencehands import cli

    control.control_dir().mkdir(parents=True, exist_ok=True)
    (control.control_dir() / ".last-active-repo").write_text("bad json")
    with pytest.raises(SystemExit, match="Cannot read last active repo"):
        cli._resolve_repo(None)
    monkeypatch.setattr("sys.argv", ["sciencehands", "status", "--repo", "o/one"])
    assert cli.main() == 0
    assert control.last_active_repo() == "o/one"


def test_failed_command_does_not_change_last_active_repo(monkeypatch):
    from sciencehands import cli

    control.remember_repo("o/one")
    monkeypatch.setattr(cli, "_reset_conversation", lambda *args: 1)
    monkeypatch.setattr("sys.argv", ["sciencehands", "reset-conversation", "--repo", "o/two"])
    assert cli.main() == 1
    assert control.last_active_repo() == "o/one"


def test_invalid_explicit_repo_does_not_replace_last_active_repo(monkeypatch):
    from sciencehands import cli

    control.remember_repo("o/one")
    monkeypatch.setattr("sys.argv", ["sciencehands", "status", "--repo", "o/two/extra"])
    with pytest.raises(SystemExit, match="OWNER/REPO"):
        cli.main()
    assert control.last_active_repo() == "o/one"


def test_last_active_repo_write_failure_is_reported(monkeypatch):
    from sciencehands import cli

    def fail(_repo):
        raise PermissionError("control directory is read-only")

    monkeypatch.setattr(cli, "remember_repo", fail)
    monkeypatch.setattr("sys.argv", ["sciencehands", "status", "--repo", "o/one"])
    with pytest.raises(SystemExit, match="Command completed.*could not save"):
        cli.main()


def test_status_names_agents_that_have_no_team_identity(monkeypatch, capsys):
    """`identity=-` read as missing data on an agent that never has one.

    Only roster-bearing agents carry a team Identity; the coadvisor and generic
    cosolvers have none by design, so the column has to say what they are instead.
    An Identity-bearing cosolver must still show its own name.
    """
    import os
    from pathlib import Path

    from sciencehands import cli

    def _sess(session_id, role, identity=None, issue=None):
        return {
            "session_id": session_id,
            "repo": REPO,
            "role": role,
            "status": "running",
            "issue_number": issue,
            "identity": identity,
        }

    Path(os.environ["SCIENCEHANDS_SESSION_REGISTRY"]).write_text(
        json.dumps(
            {
                "sessions": {
                    "a": _sess("sh_coadvisor_o__r_0", "coadvisor"),
                    "b": _sess("sh_cosolver_o__r_issue12", "cosolver", issue=12),
                    "c": _sess(
                        "sh_cosolver_o__r_issue13",
                        "cosolver",
                        identity="FishSpeciationLiteratureAgent",
                        issue=13,
                    ),
                }
            }
        )
    )
    monkeypatch.setattr("sys.argv", ["sciencehands", "status", "--repo", REPO])
    assert cli.main() == 0

    out = capsys.readouterr().out
    assert "identity=ScienceHands Coadvisor" in out
    assert "identity=ScienceHands Cosolver" in out
    assert "identity=FishSpeciationLiteratureAgent" in out  # a real Identity wins
    assert "identity=-" not in out


def test_every_agent_role_has_an_identity_label():
    """A role added to the enum without a label silently prints "-" again."""
    from sciencehands import cli

    assert {r.value for r in AgentRole} <= set(cli.ROLE_LABELS)


def test_cli_suppresses_agent_transport_events(monkeypatch):
    """__OH_EVENT__ lines are an MCP/agent protocol, not operator output.

    `sciencehands.github.gh` routes through `common.run`, which emits one event
    line per subprocess — on a terminal that buries the command's own output.
    """
    import os

    from sciencehands import cli
    from sciencehands.common import SUPPRESS_EVENTS_ENV

    monkeypatch.delenv(SUPPRESS_EVENTS_ENV, raising=False)
    monkeypatch.setattr("sys.argv", ["sciencehands", "status", "--repo", REPO])
    assert cli.main() == 0
    assert os.environ.get(SUPPRESS_EVENTS_ENV) == "1"


def test_emit_is_silent_only_when_the_flag_is_set(monkeypatch, capsys):
    from sciencehands.common import SUPPRESS_EVENTS_ENV, emit

    monkeypatch.delenv(SUPPRESS_EVENTS_ENV, raising=False)
    emit("log", msg="visible")
    assert "__OH_EVENT__" in capsys.readouterr().err  # default unchanged

    monkeypatch.setenv(SUPPRESS_EVENTS_ENV, "1")
    emit("log", msg="hidden")
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("role", ["coadvisor", "simulated_research_advisor"])
def test_daemon_presence_is_probed_by_role_lock_not_command_line(monkeypatch, role):
    import threading

    from sciencehands import cli

    monkeypatch.setattr(
        "subprocess.run", lambda *a, **k: pytest.fail("daemon presence must not use pgrep")
    )
    assert cli._daemon_is_running(REPO) is False

    acquired, release = threading.Event(), threading.Event()

    def own():
        with control.daemon_lock(REPO, role):
            acquired.set()
            release.wait(10)

    owner = threading.Thread(target=own)
    owner.start()
    try:
        assert acquired.wait(10)
        assert cli._daemon_is_running(REPO) is True
    finally:
        release.set()
        owner.join()
    assert cli._daemon_is_running(REPO) is False


MAIN_ID = "sh_coadvisor_o__r_0"


def _real_manager(tmp_path, *sessions, max_cosolvers=2):
    from sciencehands.app import session_manager as sm

    registry = sm.SessionRegistry(path=tmp_path / "sessions.json")
    for session in sessions:
        registry.register(session)
    manager = sm.SessionManager("coadvisor", registry=registry, max_cosolvers=max_cosolvers)
    assert manager._main_session_id(REPO) == MAIN_ID
    return manager


def test_retired_sessions_relaunch_as_new_work_but_unfinished_stops_stay_held(tmp_path):
    from sciencehands.app import session_manager as sm

    main = _session(MAIN_ID, role=AgentRole.COADVISOR, status=SessionStatus.STOPPED)
    retired = _session("sh_cosolver_o__r__issue7", issue=7, status=SessionStatus.STOPPED)
    manager = _real_manager(tmp_path, main, retired)

    decision = manager.route_trigger(_trigger(None))
    assert (decision.targets[0].session, decision.targets[0].action) == (main, "create_and_send")
    decision = manager.route_to_cosolver(_trigger(7))
    assert (decision.targets[0].session, decision.targets[0].action) == (retired, "create_and_send")

    manager.registry.register(_session("sh_cosolver_o__r__issue8", issue=8))
    manager.registry.register(_session("sh_cosolver_o__r__issue9", issue=9))
    assert "cosolver limit" in manager.route_to_cosolver(_trigger(7)).rejected_reason

    control.record_pending_stop(REPO, main.session_id)
    with pytest.raises(sm.SessionHeld):
        manager.route_trigger(_trigger(None))


def test_relaunch_clears_stale_resume_record_so_a_later_crash_is_not_restarted(
    tmp_path, monkeypatch
):
    from sciencehands.app import session_manager as sm

    main = _session(MAIN_ID, role=AgentRole.COADVISOR, status=SessionStatus.STOPPED)
    manager = _real_manager(tmp_path, main)
    control.record_stopped(REPO, [main.session_id])
    monkeypatch.setattr(sm, "session_is_live", lambda session: False)
    monkeypatch.setattr(
        manager, "_start_session",
        lambda session, *a: setattr(session, "status", SessionStatus.RUNNING),
    )

    target = manager.route_trigger(_trigger(None)).targets[0]
    manager.start_session(target.session, "runner.py")
    state = control.read_control(REPO)
    assert main.session_id not in state.stopped_sessions + state.completed_stops

    main.status = SessionStatus.CRASHED
    fake = FakeSessionManager([main], main_id=main.session_id)
    _reconcile(fake)
    assert fake.started == []


def test_issue_close_revokes_an_issue_scoped_stop_resume_record(tmp_path):
    cosolver = _session("sh_cosolver_o__r__issue7", issue=7)
    fake = FakeSessionManager([cosolver])
    control.set_mode(REPO, control.RunMode.STOPPED, issue_number=7)
    _reconcile(fake)
    assert cosolver.session_id in control.read_control(REPO).stopped_sessions

    manager = _real_manager(tmp_path, cosolver)
    assert manager.handle_issue_closed(REPO, 7) is False
    assert cosolver.session_id not in control.read_control(REPO).stopped_sessions

    control.set_mode(REPO, control.RunMode.RUNNING, issue_number=7)
    _reconcile(fake)
    assert fake.started == []


def test_closed_issue_is_retired_before_resume_reconciliation(tmp_path):
    cosolver = _session(
        "sh_cosolver_o__r__issue7", issue=7, status=SessionStatus.STOPPED
    )
    control.set_mode(REPO, control.RunMode.STOPPED, issue_number=7)
    control.record_stopped(REPO, [cosolver.session_id])
    manager = _real_manager(tmp_path, cosolver)

    class ClosedIssueGitHub:
        def get(self, *_args, **_kwargs):
            return [{
                "number": 7,
                "title": "done",
                "html_url": "https://github.com/o/r/issues/7",
                "closed_by": {"login": "operator"},
            }]

    state = {"seen": {"closed_issue_numbers": []}}
    _retire_closed_issues(
        ClosedIssueGitHub(), REPO, state, manager, dry_run=False
    )
    control.set_mode(REPO, control.RunMode.RUNNING, issue_number=7)

    fake = FakeSessionManager([cosolver])
    _reconcile(fake)
    assert fake.started == []
    assert cosolver.session_id not in control.read_control(REPO).stopped_sessions


@pytest.mark.parametrize(
    ("state", "github"),
    [
        ({"seen": {}}, [{"number": 7, "title": "done"}]),
        (
            {"seen": {"closed_issue_numbers": []}},
            RuntimeError("GitHub unavailable"),
        ),
    ],
    ids=["fresh-poller-state", "closure-fetch-failed"],
)
def test_resume_does_not_restart_cosolver_when_closure_is_unverified(
    state, github, tmp_path,
):
    cosolver = _session(
        "sh_cosolver_o__r__issue7", issue=7, status=SessionStatus.STOPPED
    )
    manager = FakeSessionManager([cosolver])
    control.set_mode(REPO, control.RunMode.STOPPED, issue_number=7)
    control.record_stopped(REPO, [cosolver.session_id])

    class GitHub:
        def get(self, *_args, **_kwargs):
            if isinstance(github, Exception):
                raise github
            return github

    control.set_mode(REPO, control.RunMode.RUNNING, issue_number=7)
    _retire_closed_issues(GitHub(), REPO, state, manager, dry_run=False)
    eligible = _verified_resume_sessions(GitHub(), REPO, manager)
    _reconcile(manager, resume_eligible_sessions=eligible)

    assert manager.started == []


def test_close_session_action_revokes_its_resume_record(tmp_path, monkeypatch):
    from sciencehands.app import actions

    cosolver = _session("sh_cosolver_o__r__issue7", issue=7, status=SessionStatus.STOPPED)
    manager = _real_manager(tmp_path, cosolver)
    control.record_stopped(REPO, [cosolver.session_id])
    monkeypatch.setattr(manager, "stop_session", lambda sid: None)

    actions._execute_close_session(
        actions.AgentAction(action="close_session", session_id=cosolver.session_id), manager
    )
    assert control.read_control(REPO).stopped_sessions == []
