#!/usr/bin/env python3
"""
Integration-style tests for the human-advisor + co-advisor interaction.

These are *hermetic* integration tests: they exercise the real routing,
outbox-scan, action-execution, and cross-agent messaging code paths wired
together end to end, but stub out the two external side-effects the daemon has
(tmux process launch and Docker containers) via monkeypatch. No network, LLM,
or Docker daemon is required, so they run in the default (fast) test selection.

Deployment model under test
----------------------------
The human advisor ("Alex") and the co-advisor run as two SEPARATE daemon
instances, each with its own main-role session for the repo:

  * co-advisor daemon:  main_role = COADVISOR,     mention "@sciencehands"
  * human-advisor daemon: main_role = HUMAN_ADVISOR, mention "@alex"

They do not share a process; they communicate through GitHub by @-mentioning
each other in issue/PR comments. Each daemon polls GitHub, and its poller turns
a comment that mentions its own handle into a Trigger, which SessionManager
routes to that daemon's single repo-scoped main session.

Within the co-advisor's own process, work fans out to cosolvers via the
outbox → scan_all_outboxes → execute_actions → route_to_cosolver plumbing.

The scenarios below verify the correctness of that whole choreography:

  1. A comment mentioning "@alex" routes to the human-advisor main session
     (and NOT to a co-advisor), and vice-versa — the two daemons only pick up
     the triggers addressed to them.
  2. The co-advisor delegating to a cosolver (async_delegate_tool → outbox)
     is picked up and launches exactly one per-issue cosolver.
  3. A cosolver reporting back (message_coadvisor → outbox) is delivered to the
     co-advisor's inbox as a cosolver_notification trigger.
  4. The human advisor approving on GitHub produces a mention_comment trigger
     that the co-advisor daemon routes to its main session.
  5. The human advisor's schedule_next_heartbeat is a no-op in the static
     heartbeat mode both roles ship with (regression guard on the shipped
     configs), while a dynamic co-advisor honors it.
  6. The MCP servers expose the right tool surface: the human advisor reuses the
     coadvisor's tool *functions* and registers a strict subset (no cosolver/SWE
     delegation), and those reused names stay raw async functions so they can be
     re-registered on a second FastMCP server. This last point is a regression
     guard for the agent-server image's fastmcp 2.x, where the @mcp.tool
     decorator REBINDS the name to a FunctionTool — importing that and
     re-registering raised "First argument to @tool must be a function...".
"""

from __future__ import annotations

import asyncio
import inspect
import json
from pathlib import Path
from typing import Dict, List

import pytest

import sciencehands.app.session_manager as sm
from sciencehands.app.actions import execute_actions, scan_all_outboxes
from sciencehands.app.base_runner import _notify_coadvisor_of_conversation_error
from sciencehands.app.data_models import (
    AgentRole,
    AgentSession,
    SessionStatus,
    Trigger,
)
from sciencehands.app.heartbeat import HeartbeatConfig, load_heartbeat_config
from sciencehands.app.role_config import default_role_config_filename
from sciencehands.app.session_manager import SessionManager, SessionRegistry
from sciencehands.common import load_yaml

REPO = "acme/lab"
COADVISOR_MENTION = "@sciencehands"
HUMAN_ADVISOR_MENTION = "@alex"

CONFIG_ROOT = Path(__file__).resolve().parents[2] / "sciencehands" / "agents" / "config"


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_tmux(monkeypatch: pytest.MonkeyPatch) -> Dict[str, List[str]]:
    """Stub out the two host side-effects so start_session/send are hermetic.

    Records created tmux sessions and delivered send-keys so tests can assert on
    them, and makes every tmux session appear alive (so send_message_to_session
    takes its happy path instead of marking sessions CRASHED).
    """
    created: List[str] = []
    sent: List[str] = []

    monkeypatch.setattr(
        sm, "tmux_create_session", lambda name, command, working_dir=None: created.append(name)
    )
    monkeypatch.setattr(sm, "tmux_send_keys", lambda name, keys: sent.append(name))
    monkeypatch.setattr(
        sm,
        "tmux_session_exists",
        lambda name: name in created
        or name.startswith(("sh_coadvisor_", "sh_simulated_research_advisor_")),
    )
    return {"created": created, "sent": sent}


def _manager(
    tmp_path: Path,
    *,
    role: str,
    role_config: str = "default.yaml",
    max_cosolvers: int = 6,
) -> SessionManager:
    """A SessionManager whose registry and run-root live under tmp_path."""
    registry = SessionRegistry(path=tmp_path / f"sessions_{role}.json")
    return SessionManager(
        agent_role=role,
        agent_role_config=role_config,
        registry=registry,
        max_cosolvers=max_cosolvers,
    )


def _comment_trigger(
    *, body: str, kind: str = "mention_comment", number: int = 7, key: str = "c1"
) -> Trigger:
    return Trigger(
        kind=kind,
        url=f"https://github.com/{REPO}/issues/{number}",
        title=f"Issue #{number} Discuss approach",
        body=body,
        actor="scientist",
        key=key,
        repo=REPO,
        number=number,
    )


def _write_outbox_action(ws_dir: str, action: str, payload: dict, ts_ms: int) -> Path:
    """Write an agent outbox action file exactly as the MCP tool handlers do."""
    outbox = Path(ws_dir) / "outbox"
    outbox.mkdir(parents=True, exist_ok=True)
    f = outbox / f"action_{ts_ms}.json"
    f.write_text(json.dumps({"action": action, "payload": payload}, indent=2))
    return f


def _register_main(
    mgr: SessionManager, role: AgentRole, *, status: SessionStatus = SessionStatus.IDLE
) -> AgentSession:
    """Register an already-running main session (repo-scoped) for the manager."""
    sid = mgr._main_session_id(REPO)
    session = AgentSession(
        session_id=sid,
        role=role,
        repo=REPO,
        tmux_session_name=sid,
        status=status,
    )
    mgr.registry.register(session)
    return session


# ---------------------------------------------------------------------------
# 1. Cross-daemon mention routing: each daemon only answers its own handle
# ---------------------------------------------------------------------------


def test_simulated_research_advisor_defaults_to_auto_approve_config() -> None:
    """The advisor role should default to the auto-approve benchmark config."""
    assert default_role_config_filename("simulated_research_advisor") == "level1_auto_approve.yaml"
    assert default_role_config_filename("coadvisor") == "default.yaml"


def test_human_advisor_mention_routes_to_human_advisor_main(tmp_path: Path) -> None:
    """A '@alex' comment routes to the human-advisor daemon's main session,
    creating it if absent — and it is a HUMAN_ADVISOR session, not a coadvisor."""
    ha = _manager(tmp_path, role="simulated_research_advisor", role_config="level1_auto_approve.yaml")

    trig = _comment_trigger(body=f"{HUMAN_ADVISOR_MENTION} please review PR #7")
    decision = ha.route_trigger(trig)

    assert decision.rejected_reason is None
    assert len(decision.targets) == 1
    target = decision.targets[0]
    assert target.action == "create_and_send"
    assert target.session.role == AgentRole.SIMULATED_RESEARCH_ADVISOR
    assert target.session.repo == REPO
    # The human advisor's config travels with the session it creates.
    assert target.session.role_config == "level1_auto_approve.yaml"


def test_coadvisor_and_human_advisor_daemons_route_independently(
    tmp_path: Path,
) -> None:
    """The two daemons are separate: the co-advisor daemon routes to a COADVISOR
    main session and the human-advisor daemon to a HUMAN_ADVISOR main session,
    each keyed to a distinct session id, for the same repo."""
    co = _manager(tmp_path, role="coadvisor")
    ha = _manager(tmp_path, role="simulated_research_advisor", role_config="level2_auto_approve_with_persona.yaml")

    co_target = co.route_trigger(
        _comment_trigger(body=f"{COADVISOR_MENTION} kick off work", key="co")
    ).targets[0]
    ha_target = ha.route_trigger(
        _comment_trigger(body=f"{HUMAN_ADVISOR_MENTION} approve?", key="ha")
    ).targets[0]

    assert co_target.session.role == AgentRole.COADVISOR
    assert ha_target.session.role == AgentRole.SIMULATED_RESEARCH_ADVISOR
    # Distinct sessions — a coadvisor mention never lands on the human advisor.
    assert co_target.session.session_id != ha_target.session.session_id


def test_second_mention_reuses_existing_main_session(
    tmp_path: Path, fake_tmux
) -> None:
    """A follow-up mention for a repo whose main session already exists is
    delivered to that existing session (action='send'), not a new one."""
    ha = _manager(tmp_path, role="simulated_research_advisor")
    existing = _register_main(ha, AgentRole.SIMULATED_RESEARCH_ADVISOR)

    decision = ha.route_trigger(
        _comment_trigger(body=f"{HUMAN_ADVISOR_MENTION} follow-up", key="c2")
    )
    assert len(decision.targets) == 1
    assert decision.targets[0].action == "send"
    assert decision.targets[0].session.session_id == existing.session_id


# ---------------------------------------------------------------------------
# 2. Co-advisor delegates to a cosolver via the outbox protocol
# ---------------------------------------------------------------------------


def test_coadvisor_delegation_launches_single_cosolver(
    tmp_path: Path, fake_tmux, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End to end: coadvisor writes a launch_cosolver action to its outbox, the
    daemon scans + executes it, and exactly one per-issue cosolver is launched
    with the issue number carried through."""
    monkeypatch.setenv("HOME", str(tmp_path))  # start_session writes under ~/.sciencehands_runs
    co = _manager(tmp_path, role="coadvisor", max_cosolvers=6)

    coadvisor = _register_main(co, AgentRole.COADVISOR)
    coadvisor.workspace_dir = str(tmp_path / "co_ws")
    Path(coadvisor.workspace_dir).mkdir(parents=True, exist_ok=True)
    co.registry.save()

    # Coadvisor's MCP async_delegate_tool would write exactly this file.
    _write_outbox_action(
        coadvisor.workspace_dir,
        "launch_cosolver",
        {
            "task_description": "Analyze the temperature dataset and summarize trends.",
            "issue_url": f"https://github.com/{REPO}/issues/42",
            "identity": "DataAnalysisAgent",
            "identity_class": "data_analysis_agent",
        },
        ts_ms=1_000,
    )

    actions = scan_all_outboxes(co)
    assert len(actions) == 1
    assert actions[0].action == "launch_cosolver"

    runner = "python /repo/sciencehands/app/base_runner.py"
    execute_actions(actions, co, runner, dry_run=False)

    cosolvers = co.registry.find_cosolvers(REPO)
    assert len(cosolvers) == 1
    cs = cosolvers[0]
    assert cs.role == AgentRole.COSOLVER
    assert cs.issue_number == 42
    assert cs.identity == "DataAnalysisAgent"
    assert cs.identity_class == "data_analysis_agent"
    # The launch actually created a tmux session for the cosolver.
    assert cs.tmux_session_name in fake_tmux["created"]


def test_repeat_delegation_same_issue_reuses_cosolver(
    tmp_path: Path, fake_tmux, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second delegation for the SAME issue is enqueued to the existing
    cosolver's inbox rather than spawning a second one (per-issue scoping)."""
    monkeypatch.setenv("HOME", str(tmp_path))
    co = _manager(tmp_path, role="coadvisor")

    coadvisor = _register_main(co, AgentRole.COADVISOR)
    coadvisor.workspace_dir = str(tmp_path / "co_ws")
    Path(coadvisor.workspace_dir).mkdir(parents=True, exist_ok=True)
    co.registry.save()

    payload = {
        "task_description": "First task.",
        "issue_url": f"https://github.com/{REPO}/issues/42",
    }
    _write_outbox_action(coadvisor.workspace_dir, "launch_cosolver", payload, ts_ms=1_000)
    execute_actions(scan_all_outboxes(co), co, "python r.py", dry_run=False)
    assert len(co.registry.find_cosolvers(REPO)) == 1
    # Second delegation, same issue -> should reuse, not spawn a new cosolver.
    payload2 = {**payload, "task_description": "Follow-up task."}
    _write_outbox_action(coadvisor.workspace_dir, "launch_cosolver", payload2, ts_ms=2_000)
    execute_actions(scan_all_outboxes(co), co, "python r.py", dry_run=False)

    cosolvers = co.registry.find_cosolvers(REPO)
    assert len(cosolvers) == 1, "same-issue re-delegation must not fork a new cosolver"


def test_message_cosolver_resolves_coadvisor_in_sender_repository(
    tmp_path: Path, fake_tmux, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sciencehands.app.actions import AgentAction, _execute_message_cosolver

    co = _manager(tmp_path, role="coadvisor")
    other_repo_coadvisor = AgentSession(
        session_id="sh_coadvisor_other__repo",
        role=AgentRole.COADVISOR,
        repo="other/repo",
        tmux_session_name="other",
        status=SessionStatus.IDLE,
    )
    sender = _register_main(co, AgentRole.COADVISOR)
    cosolver = AgentSession(
        session_id="sh_cosolver_acme__lab__issue42",
        role=AgentRole.COSOLVER,
        repo=REPO,
        issue_number=42,
        tmux_session_name="cosolver",
        status=SessionStatus.IDLE,
    )
    cosolver.workspace_dir = str(tmp_path / "cosolver_ws")
    Path(cosolver.workspace_dir).mkdir()
    fake_tmux["created"].append("cosolver")
    co.registry.register(other_repo_coadvisor)
    co.registry.register(cosolver)

    recipients = _execute_message_cosolver(
        AgentAction(
            action="message_cosolver",
            session_id=sender.session_id,
            payload={
                "issue_url": f"https://github.com/{REPO}/issues/42",
                "message": "continue",
            },
        ),
        co,
    )

    assert recipients == [cosolver]
    assert fake_tmux["sent"] == ["cosolver"]


def test_delegation_respects_max_cosolvers_cap(
    tmp_path: Path, fake_tmux, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the human-advisor-style cap of max_cosolvers=1, a delegation for a
    second distinct issue is rejected rather than launched."""
    monkeypatch.setenv("HOME", str(tmp_path))
    co = _manager(tmp_path, role="coadvisor", max_cosolvers=1)

    coadvisor = _register_main(co, AgentRole.COADVISOR)
    coadvisor.workspace_dir = str(tmp_path / "co_ws")
    Path(coadvisor.workspace_dir).mkdir(parents=True, exist_ok=True)
    co.registry.save()

    _write_outbox_action(
        coadvisor.workspace_dir,
        "launch_cosolver",
        {"task_description": "t1", "issue_url": f"https://github.com/{REPO}/issues/1"},
        ts_ms=1_000,
    )
    _write_outbox_action(
        coadvisor.workspace_dir,
        "launch_cosolver",
        {"task_description": "t2", "issue_url": f"https://github.com/{REPO}/issues/2"},
        ts_ms=2_000,
    )
    execute_actions(scan_all_outboxes(co), co, "python r.py", dry_run=False)

    # Only the first issue's cosolver should exist; the second was capped out.
    cosolvers = co.registry.find_cosolvers(REPO)
    assert len(cosolvers) == 1
    assert cosolvers[0].issue_number == 1


# ---------------------------------------------------------------------------
# 3. Cosolver reports back to the co-advisor
# ---------------------------------------------------------------------------


def test_cosolver_message_delivered_to_coadvisor_inbox(
    tmp_path: Path, fake_tmux
) -> None:
    """A cosolver's message_coadvisor action is routed to the coadvisor's inbox
    as a cosolver_notification trigger carrying the message body."""
    co = _manager(tmp_path, role="coadvisor")

    coadvisor = _register_main(co, AgentRole.COADVISOR)
    coadvisor.workspace_dir = str(tmp_path / "co_ws")
    Path(coadvisor.workspace_dir).mkdir(parents=True, exist_ok=True)

    # A live per-issue cosolver that will "report back".
    cosolver = AgentSession(
        session_id="sh_cosolver_acme__lab__issue42",
        role=AgentRole.COSOLVER,
        repo=REPO,
        tmux_session_name="sh_cosolver_acme__lab__issue42",
        status=SessionStatus.RUNNING,
        issue_number=42,
        workspace_dir=str(tmp_path / "cs_ws"),
    )
    Path(cosolver.workspace_dir).mkdir(parents=True, exist_ok=True)
    co.registry.register(cosolver)
    co.registry.register(coadvisor)

    _write_outbox_action(
        cosolver.workspace_dir,
        "message_coadvisor",
        {"message": "Work contract complete. Trends: warming since 1990."},
        ts_ms=3_000,
    )

    actions = scan_all_outboxes(co)
    assert [a.action for a in actions] == ["message_coadvisor"]
    execute_actions(actions, co, "python r.py", dry_run=False)

    inbox = Path(coadvisor.workspace_dir) / "inbox"
    msgs = sorted(inbox.glob("trigger_*.json"))
    assert len(msgs) == 1
    delivered = json.loads(msgs[0].read_text())
    assert delivered["kind"] == "cosolver_notification"
    assert "Work contract complete" in delivered["body"]
    assert delivered["actor"] == f"cosolver:{cosolver.session_id}"


def test_conversation_error_message_coadvisor_delivered_to_inbox(
    tmp_path: Path, fake_tmux
) -> None:
    co = _manager(tmp_path, role="coadvisor")
    coadvisor = _register_main(co, AgentRole.COADVISOR)
    coadvisor.workspace_dir = str(tmp_path / "co_ws")
    Path(coadvisor.workspace_dir).mkdir(parents=True, exist_ok=True)
    cosolver = AgentSession(
        session_id="sh_cosolver_acme__lab__issue42",
        role=AgentRole.COSOLVER,
        repo=REPO,
        tmux_session_name="sh_cosolver_acme__lab__issue42",
        status=SessionStatus.RUNNING,
        issue_number=42,
        workspace_dir=str(tmp_path / "cs_ws"),
    )
    co.registry.register(cosolver)
    co.registry.register(coadvisor)

    action_path = _notify_coadvisor_of_conversation_error(
        outbox=Path(cosolver.workspace_dir) / "outbox",
        agent_name="cosolver",
        identity="DataAnalysisAgent",
        repo=REPO,
        issue_number=42,
        conversation_id="conversation-123",
        error=RuntimeError("Remote conversation got stuck"),
        traceback_text="Traceback:\nRuntimeError: Remote conversation got stuck",
    )
    assert action_path is not None

    execute_actions(scan_all_outboxes(co), co, "python r.py", dry_run=False)

    messages = sorted((Path(coadvisor.workspace_dir) / "inbox").glob("trigger_*.json"))
    assert len(messages) == 1
    delivered = json.loads(messages[0].read_text())
    assert delivered["kind"] == "cosolver_notification"
    assert "terminated without completing" in delivered["body"]
    assert "runner remains alive" in delivered["body"]
    assert "Issue: #42" in delivered["body"]
    assert "conversation-123" in delivered["body"]
    assert "Remote conversation got stuck" in delivered["body"]


def test_message_coadvisor_dropped_when_no_coadvisor(
    tmp_path: Path, fake_tmux
) -> None:
    """If a cosolver reports back but its repo has no live coadvisor, the action
    is a no-op (message dropped) rather than raising."""
    co = _manager(tmp_path, role="coadvisor")

    cosolver = AgentSession(
        session_id="sh_cosolver_acme__lab__issue9",
        role=AgentRole.COSOLVER,
        repo=REPO,
        tmux_session_name="sh_cosolver_acme__lab__issue9",
        status=SessionStatus.RUNNING,
        issue_number=9,
        workspace_dir=str(tmp_path / "cs_ws"),
    )
    Path(cosolver.workspace_dir).mkdir(parents=True, exist_ok=True)
    co.registry.register(cosolver)

    _write_outbox_action(
        cosolver.workspace_dir, "message_coadvisor", {"message": "hello?"}, ts_ms=4_000
    )
    actions = scan_all_outboxes(co)
    # Must not raise even though there is no coadvisor to receive it.
    execute_actions(actions, co, "python r.py", dry_run=False)
    assert not fake_tmux["sent"], "no delivery should have occurred"


# ---------------------------------------------------------------------------
# 4. Human advisor's approval reaches the co-advisor daemon
# ---------------------------------------------------------------------------


def test_human_approval_comment_routes_to_coadvisor(tmp_path: Path) -> None:
    """When Alex posts an approval mentioning '@sciencehands', the co-advisor
    daemon's poller yields a mention_comment trigger that routes to the coadvisor
    main session (this is how a human/simulated approval flows back)."""
    co = _manager(tmp_path, role="coadvisor")

    approval = _comment_trigger(
        body=f"{COADVISOR_MENTION} Looks good — approved, please proceed.",
        kind="mention_comment",
        number=7,
        key="approval-1",
    )
    decision = co.route_trigger(approval)

    assert len(decision.targets) == 1
    target = decision.targets[0]
    assert target.session.role == AgentRole.COADVISOR
    assert target.trigger.body.startswith(COADVISOR_MENTION)
    assert target.trigger.number == 7


# ---------------------------------------------------------------------------
# 5. Heartbeat scheduling honors each role's shipped config
# ---------------------------------------------------------------------------


def _load_heartbeat(role: str, config_filename: str) -> HeartbeatConfig:
    path = CONFIG_ROOT / role / config_filename
    return load_heartbeat_config(load_yaml(path), path)


def test_shipped_human_advisor_config_is_static_heartbeat(tmp_path: Path) -> None:
    """Regression guard: all shipped human_advisor configs use static heartbeat
    mode, so schedule_next_heartbeat requests are ignored (returns None)."""
    from sciencehands.app.heartbeat import apply_next_heartbeat

    for cfg_name in (
        "level1_auto_approve.yaml",
        "level2_auto_approve_with_persona.yaml",
        "level3_pr_review_with_persona.yaml",
    ):
        cfg = _load_heartbeat("simulated_research_advisor", cfg_name)
        assert cfg.is_static, f"{cfg_name} expected static heartbeat mode"
        state: dict = {}
        # A scheduling request in static mode is a documented no-op.
        assert apply_next_heartbeat(state, cfg, 2.0) is None
        assert "heartbeat" not in state


def test_dynamic_coadvisor_honors_schedule_and_snaps_to_grid() -> None:
    """A co-advisor running in dynamic mode honors schedule_next_heartbeat and
    snaps the requested hours onto the configured [min, max] step grid."""
    from sciencehands.app.heartbeat import apply_next_heartbeat

    cfg = HeartbeatConfig(
        first_minutes=10, min_hours=0.5, max_hours=6.0, step_hours=0.5, mode="dynamic"
    )
    state: dict = {}
    # 1.3h snaps to the nearest 0.5h step -> 1.5h, and next_at is scheduled.
    snapped = apply_next_heartbeat(state, cfg, 1.3)
    assert snapped == 1.5
    assert state["heartbeat"]["next_at"] > 0
    # Out-of-range requests clamp to the grid bounds.
    assert cfg.snap_hours(0.01) == 0.5
    assert cfg.snap_hours(99) == 6.0


# ---------------------------------------------------------------------------
# 6. MCP tool surface: human advisor reuses the coadvisor's tool functions
#    and exposes a strict subset. Hermetic (no Docker/LLM) — imports the MCP
#    server modules and inspects what they register.
# ---------------------------------------------------------------------------

# Full coadvisor surface and the delegation tools the human advisor must NOT get.
COADVISOR_EXPECTED_TOOLS = {
    "async_delegate_tool",
    "message_cosolver",
    "delegate_to_swe_agent",
    "post_issue_PR_comment",
    "post_team_discussion_comment",
    "submit_team_roster_and_plan_update",
    "schedule_next_heartbeat",
    "list_available_roles",
}
COADVISOR_ONLY_TOOLS = {"async_delegate_tool", "message_cosolver", "delegate_to_swe_agent"}


def _registered_tool_names(mcp) -> set:
    """Tool names registered on a FastMCP instance, across fastmcp 2.x/3.x.

    ``_list_tools()`` is async on both; run it to completion and read the names.
    """
    tools = asyncio.run(mcp._list_tools())
    return {t.name for t in tools}


def test_coadvisor_tools_are_raw_functions_not_wrapped() -> None:
    """The coadvisor tool names in COADVISOR_TOOLS must be plain async functions,
    NOT FastMCP tool wrappers. On the agent-server image's fastmcp 2.x, the
    @mcp.tool decorator rebinds the name to a FunctionTool; if that regressed,
    the human advisor's re-registration of these same objects would raise."""
    from thes_mcp.coadvisor import delegation_mcp_server as co

    assert set(co.COADVISOR_TOOLS) == COADVISOR_EXPECTED_TOOLS
    for name, fn in co.COADVISOR_TOOLS.items():
        assert inspect.iscoroutinefunction(fn), (
            f"{name} must be a raw async function so other role servers can "
            f"re-register it; got {type(fn).__name__}"
        )


def test_human_advisor_reuses_coadvisor_tool_functions() -> None:
    """The human advisor imports the SAME function objects as the coadvisor —
    genuine reuse, not a copy."""
    from thes_mcp.coadvisor import delegation_mcp_server as co
    from thes_mcp.simulated_research_advisor import mcp_server as ha

    for name, fn in ha.ADVISOR_TOOLS.items():
        assert fn is co.COADVISOR_TOOLS[name], (
            f"human advisor's {name} should be the coadvisor's exact function object"
        )


def test_human_advisor_registers_subset_without_delegation_tools() -> None:
    """At import the human advisor server exposes its base tools and NONE of the
    coadvisor-only delegation tools."""
    from thes_mcp.simulated_research_advisor import mcp_server as ha

    names = _registered_tool_names(ha.mcp)
    # No cosolver/SWE delegation for Alex.
    assert names.isdisjoint(COADVISOR_ONLY_TOOLS), (
        f"human advisor must not expose delegation tools; found "
        f"{names & COADVISOR_ONLY_TOOLS}"
    )
    # The base communication/team tools are present.
    assert {
        "post_issue_PR_comment",
        "post_team_discussion_comment",
        "submit_team_roster_and_plan_update",
        "list_available_roles",
    }.issubset(names)


def test_coadvisor_registers_full_surface_and_ablation_drops_heartbeat() -> None:
    """register_tools on the coadvisor surface exposes all 8 tools; ablating
    schedule_next_heartbeat (static heartbeat mode) drops exactly that one."""
    from fastmcp import FastMCP

    from thes_mcp.coadvisor import delegation_mcp_server as co
    from thes_mcp.shared.research_tools import register_tools

    full = FastMCP("coadvisor_test_full", mask_error_details=False)
    register_tools(full, co.COADVISOR_TOOLS)
    assert _registered_tool_names(full) == COADVISOR_EXPECTED_TOOLS

    ablated = FastMCP("coadvisor_test_ablated", mask_error_details=False)
    register_tools(ablated, co.COADVISOR_TOOLS, ablate={"schedule_next_heartbeat"})
    assert _registered_tool_names(ablated) == (
        COADVISOR_EXPECTED_TOOLS - {"schedule_next_heartbeat"}
    )
