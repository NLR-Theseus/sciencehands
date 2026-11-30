"""Concurrent cosolver deployment tests.

Validates the routing + port-allocation surface that lets multiple
cosolvers run side-by-side for different issues in the same repo:

  - Distinct ``(repo, issue_number)`` pairs spawn distinct sessions with
    stable, non-colliding deterministic ports.
  - Re-delegating to the same issue reuses the existing session
    (any non-stopped/crashed status) instead of spawning a duplicate —
    the regression from the previous "stuck at STARTING" bug.
  - The per-repo cap from the role-config YAML is enforced; further
    deliveries are rejected with a clear reason.
  - The TCP probe in ``base_runner._is_port_free`` matches Docker's own
    check, so the deterministic-port fallback actually fires when
    something already holds the preferred port (the macOS bug we hit).

These run without real tmux or Docker. The single end-to-end shape we
can't verify here — actually launching N concurrent containers — is
covered by tests/app/test_cosolver_from_coadvisor_outbox.py, which
needs real GH_TOKEN / LLM_API_KEY and is intentionally a manual script.
"""

from __future__ import annotations

import hashlib
import socket

import pytest

from sciencehands.app.base_runner import _find_free_port, _is_port_free
from sciencehands.app.data_models import (
    AgentRole,
    SessionStatus,
    Trigger,
)
from sciencehands.app.session_manager import (
    SessionManager,
    SessionRegistry,
    _make_cosolver_session_id,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _trigger(repo: str, n: int, key: str | None = None) -> Trigger:
    return Trigger(
        kind="cosolver_task",
        url=f"https://github.com/{repo}/issues/{n}",
        title=f"task #{n}",
        body=f"body for {n}",
        actor="coadvisor:test",
        key=key or f"cosolver_task_{n}",
        repo=repo,
        number=n,
    )


def _preferred_port_for(session_id: str, host_port: int = 8010) -> int:
    """Re-implement base_runner's deterministic offset for assertion."""
    return host_port + (
        int.from_bytes(hashlib.sha256(session_id.encode()).digest()[:4], "big") % 1000
    )


@pytest.fixture
def mgr(tmp_path, monkeypatch):
    """SessionManager backed by a throwaway registry; tmux is faked alive
    so the send_message path doesn't reject our synthetic sessions."""
    import sciencehands.app.session_manager as sm

    monkeypatch.setattr(sm, "tmux_session_exists", lambda name: True)
    reg = SessionRegistry(path=tmp_path / "sessions.json")
    return SessionManager(
        agent_role="coadvisor",
        registry=reg,
        max_cosolvers=3,
    )


def _register_started(mgr: SessionManager, decision):
    """Mimic ``SessionManager.start_session`` minus tmux: register the
    new session and mark it STARTING. Routing must treat it as alive."""
    target = decision.targets[0]
    assert target.action == "create_and_send"
    sess = target.session
    sess.status = SessionStatus.STARTING
    mgr.registry.register(sess)
    return sess


# ---------------------------------------------------------------------------
# Routing: concurrent issues each get their own session
# ---------------------------------------------------------------------------


def test_three_distinct_issues_get_three_distinct_sessions(mgr):
    repo = "o/r"
    sids = []
    for n in (22, 23, 99):
        d = mgr.route_to_cosolver(_trigger(repo, n))
        assert d.rejected_reason is None
        assert d.targets[0].action == "create_and_send"
        sids.append(_register_started(mgr, d).session_id)
    assert len(set(sids)) == 3
    # Issue number is embedded in the session id so any external lookup
    # (e.g. `sciencehands stop --issue N`, workspace inspection) can map back to it.
    for n, sid in zip((22, 23, 99), sids):
        assert sid.endswith(f"__issue{n}")
        assert AgentRole.COSOLVER.value in sid
        assert "o__r" in sid  # repo slug with / replaced by __


def test_redelegation_to_same_issue_reuses_session(mgr):
    """The bug we fixed: STARTING (and IDLE/WAITING/RUNNING) cosolvers
    used to be invisible to the routing reuse check, causing a fresh
    container to be spawned for every delegation."""
    repo = "o/r"
    sess = _register_started(mgr, mgr.route_to_cosolver(_trigger(repo, 22)))

    for st in (
        SessionStatus.STARTING,
        SessionStatus.RUNNING,
        SessionStatus.IDLE,
        SessionStatus.WAITING,
    ):
        sess.status = st
        d = mgr.route_to_cosolver(_trigger(repo, 22))
        assert d.rejected_reason is None
        assert d.targets[0].action == "send", (
            f"expected reuse when status={st.value}, "
            f"got action={d.targets[0].action}"
        )
        assert d.targets[0].session.session_id == sess.session_id


def test_crashed_session_requires_explicit_stop_before_resume(mgr, tmp_path, monkeypatch):
    from sciencehands.app import control
    from sciencehands.app.session_manager import SessionHeld

    monkeypatch.setenv(control.CONTROL_DIR_ENV, str(tmp_path / "control"))
    repo = "o/r"
    sess = _register_started(mgr, mgr.route_to_cosolver(_trigger(repo, 22)))
    sess.status = SessionStatus.CRASHED

    with pytest.raises(SessionHeld, match="without explicit resume eligibility"):
        mgr.route_to_cosolver(_trigger(repo, 22))

    control.record_stopped(repo, [sess.session_id])
    d = mgr.route_to_cosolver(_trigger(repo, 22))
    assert d.targets[0].action == "create_and_send"
    # Session id and therefore workspace_dir are stable per (repo, issue),
    # so the next runner reuses the same disk slot.
    assert d.targets[0].session.session_id == sess.session_id


# ---------------------------------------------------------------------------
# Cap enforcement
# ---------------------------------------------------------------------------


def test_per_repo_cap_rejects_beyond_max_cosolvers(mgr):
    repo = "o/r"
    # Fill to max_cosolvers=3.
    for n in (22, 23, 99):
        _register_started(mgr, mgr.route_to_cosolver(_trigger(repo, n)))

    overflow = mgr.route_to_cosolver(_trigger(repo, 42))
    assert overflow.targets == []
    assert overflow.rejected_reason is not None
    assert "limit" in overflow.rejected_reason
    assert "42" in overflow.rejected_reason  # error names the rejected issue


def test_cap_is_per_repo_not_global(mgr):
    repo_a = "o/a"
    repo_b = "o/b"
    for n in (22, 23, 99):
        _register_started(mgr, mgr.route_to_cosolver(_trigger(repo_a, n)))

    # repo_a is at its cap, but repo_b should still accept new cosolvers.
    d = mgr.route_to_cosolver(_trigger(repo_b, 1))
    assert d.rejected_reason is None
    assert d.targets[0].action == "create_and_send"


def test_missing_issue_number_rejected_cleanly(mgr):
    bad = Trigger(
        kind="cosolver_task",
        url="",
        title="",
        body="",
        actor="",
        key="k",
        repo="o/r",
        number=None,
    )
    d = mgr.route_to_cosolver(bad)
    assert d.targets == []
    assert d.rejected_reason is not None
    assert "issue number" in d.rejected_reason


# ---------------------------------------------------------------------------
# Port allocation under concurrent deployment
# ---------------------------------------------------------------------------


def test_preferred_ports_are_stable_per_session():
    sid = _make_cosolver_session_id("o/r", 22)
    # Stability across calls (no PYTHONHASHSEED dependence).
    assert _preferred_port_for(sid) == _preferred_port_for(sid)


def test_preferred_ports_for_concurrent_issues_are_distinct():
    """Sanity over a wider sample than just the three issues we test
    elsewhere — guards against a future hash-mod-N change accidentally
    shrinking the range."""
    sids = [_make_cosolver_session_id("o/r", n) for n in range(20)]
    ports = [_preferred_port_for(sid) for sid in sids]
    # 20 samples over 1000 candidate offsets: expected ~0.19 collisions.
    # We require at least 18 distinct so the test isn't flaky on the
    # rare double-birthday.
    distinct = len(set(ports))
    assert distinct >= 18, (
        f"port allocator landed on too many duplicates "
        f"({distinct}/20 distinct): {ports}"
    )


def test_probe_matches_docker_check_for_zero_zero_zero_zero_binding():
    """Reproduces the macOS false-positive that caused the original
    crash: if something is bound to 0.0.0.0:N, our probe must report
    it busy (the old loopback+SO_REUSEADDR probe lied)."""
    busy = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    busy.bind(("0.0.0.0", 0))
    busy.listen(1)
    busy_port = busy.getsockname()[1]
    try:
        assert _is_port_free(busy_port) is False
    finally:
        busy.close()


def test_find_free_port_falls_forward_past_busy_port():
    busy = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    busy.bind(("0.0.0.0", 0))
    busy.listen(1)
    busy_port = busy.getsockname()[1]
    try:
        chosen = _find_free_port(busy_port, max_tries=50)
        assert chosen != busy_port
        assert chosen > busy_port
    finally:
        busy.close()


def test_find_free_port_returns_start_when_free():
    # Use a high port likely free in the test env; skip if it isn't.
    candidate = 56789
    if not _is_port_free(candidate):
        pytest.skip(f"{candidate} unexpectedly in use on this host")
    assert _find_free_port(candidate, max_tries=10) == candidate


def test_find_free_port_raises_with_actionable_message_when_exhausted():
    busy = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    busy.bind(("0.0.0.0", 0))
    busy.listen(1)
    busy_port = busy.getsockname()[1]
    try:
        # max_tries=1 means the only candidate is the busy one.
        with pytest.raises(RuntimeError) as exc:
            _find_free_port(busy_port, max_tries=1)
        msg = str(exc.value)
        assert "no free port" in msg
        # Caller should be told what to clean up.
        assert "agent-server" in msg
    finally:
        busy.close()


# ---------------------------------------------------------------------------
# Combined: concurrent deployment yields distinct sessions AND ports
# ---------------------------------------------------------------------------


def test_concurrent_deployment_distinct_sessions_and_ports(mgr):
    """Rapid-fire delegation of three issues to the same repo: each call
    returns a distinct create_and_send target, and the deterministic
    ports the runners would pick are all distinct. This is the shape the
    daemon hits when the coadvisor drains the outbox at the top of a
    poll cycle."""
    repo = "o/r"
    deployed = []
    for n in (22, 23, 99):
        d = mgr.route_to_cosolver(_trigger(repo, n))
        assert d.rejected_reason is None
        sess = _register_started(mgr, d)
        deployed.append((sess.session_id, _preferred_port_for(sess.session_id)))

    sids = [sid for sid, _ in deployed]
    ports = [p for _, p in deployed]
    assert len(set(sids)) == 3, f"duplicate session ids: {sids}"
    assert len(set(ports)) == 3, f"port collision among concurrent issues: {ports}"


def test_concurrent_deployment_with_one_preferred_port_held(mgr):
    """End-to-end shape: route three concurrent issues; for one of them
    hold its preferred port; verify the runner-side ``_find_free_port``
    falls forward instead of crashing, and the other two get their
    deterministic ports unchanged."""
    repo = "o/r"
    decisions = [mgr.route_to_cosolver(_trigger(repo, n)) for n in (22, 23, 99)]
    sids = [_register_started(mgr, d).session_id for d in decisions]
    preferred = [_preferred_port_for(s) for s in sids]

    # Hold the first session's preferred port to simulate a stale container.
    held = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    held.bind(("0.0.0.0", preferred[0]))
    held.listen(1)
    try:
        chosen = [_find_free_port(p, max_tries=50) for p in preferred]
        # The held one falls forward; the others get their preferred port.
        assert chosen[0] != preferred[0]
        assert chosen[0] > preferred[0]
        assert chosen[1] == preferred[1]
        assert chosen[2] == preferred[2]
        # All three resolve to distinct ports — the actual deployment shape.
        assert len(set(chosen)) == 3
    finally:
        held.close()

