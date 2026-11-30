import json
import os
import uuid
from pathlib import Path

import pytest

from sciencehands.app import conversation_state
from sciencehands.viewer.event_reader import (
    TURN_FOLLOWUP,
    TURN_INITIAL,
    discover_sessions,
    discover_archive_sessions,
    load_turns,
)


def _event(path: Path, index: int, payload: dict) -> None:
    (path / f"event-{index:05d}-{index:08x}-x.json").write_text(json.dumps(payload))


def _user_message(text: str) -> dict:
    return {
        "kind": "MessageEvent",
        "source": "user",
        "timestamp": "2026-08-24T22:42:33",
        "llm_message": {"role": "user", "content": [{"type": "text", "text": text}]},
    }


def _agent_message(text: str) -> dict:
    return {
        "kind": "MessageEvent",
        "source": "agent",
        "timestamp": "2026-08-24T22:43:00",
        "llm_message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
    }


INITIAL_PROMPT = (
    "## Current Trigger\nKind: discussion_comment\nRepo: owner/repo\n"
    "Discussion: #2\nActor: alice\nURL: https://example.invalid/d/2\n\n"
    "## Discussion Comment\nhello"
)
FOLLOWUP_PROMPT = (
    "New event: **issue_comment**\nIssue/PR: #7\nURL: https://example.invalid/i/7\n"
    "From: bob\n\n---\nMessage:\nping"
)


@pytest.fixture
def run_root(tmp_path: Path) -> Path:
    root = tmp_path / "runs"
    conv = root / "sh_coadvisor_owner__repo_0" / "agent_conversations" / "abc123"
    events = conv / "events"
    events.mkdir(parents=True)
    conv.joinpath("meta.json").write_text(
        json.dumps(
            {
                "agent": {
                    "llm": {
                        "model": "litellm_proxy/gpt-5-mini",
                        "api_key": "gAAAAABqjMjYhgsSNWJFtUH4Ntrz6dv9eq-h6ubbpoh_B71O0Xlf",  # gitleaks:allow (fake)
                    }
                }
            }
        )
    )
    _event(events, 0, {"kind": "SystemPromptEvent", "source": "agent",
                       "system_prompt": {"type": "text", "text": "You are the Coadvisor."}})
    _event(events, 1, _user_message(INITIAL_PROMPT))
    _event(events, 2, {"kind": "ActionEvent", "source": "agent"})
    _event(events, 3, {"kind": "ObservationEvent", "source": "environment"})
    _event(events, 4, _agent_message("done"))
    _event(events, 5, _user_message(FOLLOWUP_PROMPT))
    _event(events, 6, {"kind": "ActionEvent", "source": "agent"})
    (root / "sh_coadvisor_owner__repo_0" / "usage.json").write_text(
        json.dumps({"combined": {"cost": 0.25, "prompt_tokens": 10, "completion_tokens": 5}})
    )
    (root / "sh_coadvisor_owner__repo_0" / "status.json").write_text(
        json.dumps({"status": "idle", "detail": "ok"})
    )
    return root


def test_discover_sessions_reads_sidecars(run_root: Path, tmp_path: Path):
    sessions = discover_sessions(run_root, tmp_path / "missing_registry.json")
    assert len(sessions) == 1
    s = sessions[0]
    assert s.session_id == "sh_coadvisor_owner__repo_0"
    assert s.role == "coadvisor"
    assert s.model == "litellm_proxy/gpt-5-mini"
    assert s.status == "idle"
    assert s.cost == pytest.approx(0.25)
    assert s.turn_count == 2
    assert s.conversation_note == "Current conversation"
    assert s.execution_status == "unknown"
    assert "healthy" not in s.execution_label.lower()


def test_execution_error_is_not_hidden_by_idle_runner(run_root: Path):
    session_dir = run_root / "sh_coadvisor_owner__repo_0"
    conv = session_dir / "agent_conversations" / "abc123"
    _event(conv / "events", 7, {
        "kind": "ConversationStateUpdateEvent",
        "key": "execution_status", "value": "error", "id": "failure",
    })
    summary = discover_sessions(run_root)[0]
    assert summary.status == "idle"
    assert summary.status_detail == "ok"
    assert summary.execution_status == "error"
    assert "no observed progress" not in summary.execution_label
    assert summary.to_dict()["execution_status"] == "error"


def test_archive_health_uses_selected_conversation_and_keeps_metadata(run_root: Path):
    session_dir = run_root / "sh_coadvisor_owner__repo_0"
    conversation_state.write_state(session_dir / "agent_conversations", epoch=1)
    conv = session_dir / "agent_conversations" / "abc123"
    _event(conv / "events", 7, {
        "kind": "ConversationStateUpdateEvent",
        "key": "execution_status", "value": "stuck",
    })
    summary = discover_sessions(run_root)[0]
    assert summary.conv_dir == conv
    assert summary.execution_status == "stuck"
    assert summary.conversation_note == "Archived conversation (reset pending)"
    assert summary.previous_conversation_failure == ""


@pytest.mark.parametrize("active_status", ["unknown", "error", "running"])
def test_previous_failure_is_separate_from_fresh_active_health(
    run_root: Path, active_status: str,
):
    from sciencehands.app.conversation_health import ConversationHealth, record_outcome

    session_dir = run_root / "sh_coadvisor_owner__repo_0"
    root = session_dir / "agent_conversations"
    archived = root / uuid.uuid5(
        uuid.NAMESPACE_URL, conversation_state.conversation_key(session_dir.name, 0)
    ).hex
    (archived / "events").mkdir(parents=True)
    record_outcome(archived, ConversationHealth(execution_status="error"))
    conversation_state.write_state(root, epoch=1)
    active = root / uuid.uuid5(
        uuid.NAMESPACE_URL, conversation_state.conversation_key(session_dir.name, 1)
    ).hex
    (active / "events").mkdir(parents=True)
    if active_status == "running":
        _event(active / "events", 0, {"kind": "ActionEvent"})
    record_outcome(active, ConversationHealth(execution_status=active_status))

    summary = discover_sessions(run_root)[0]
    assert summary.conv_dir == active
    assert summary.execution_status == active_status
    assert summary.conversation_note == "Current conversation"
    assert bool(summary.previous_conversation_failure) == (active_status == "unknown")
    if active_status == "unknown":
        assert summary.previous_conversation_failure == (
            f"{archived.name}: error (no observed progress)"
        )
        assert summary.to_dict()["previous_conversation_failure"]


def test_registry_defaults_to_selected_run_root(run_root, monkeypatch):
    monkeypatch.delenv("SCIENCEHANDS_SESSION_REGISTRY", raising=False)
    (run_root / "sessions.json").write_text(json.dumps({"sessions": {
        "sh_coadvisor_owner__repo_0": {"repo": "owner/repo", "identity": "CustomAgent"}
    }}))
    assert discover_sessions(run_root)[0].identity == "CustomAgent"


@pytest.mark.parametrize(
    ("session_id", "expected_role"),
    [
        ("sh_swe_owner__repo__123456", "swe-agent"),
        ("sh_simulated_research_advisor_owner__repo_0", "simulated_research_advisor"),
    ],
)
def test_registry_free_session_uses_prompt_repo_and_role(
    run_root: Path, tmp_path: Path, session_id: str, expected_role: str
):
    events = run_root / session_id / "agent_conversations" / "c1" / "events"
    events.mkdir(parents=True)
    _event(events, 0, _user_message(INITIAL_PROMPT))
    session = next(
        summary for summary in discover_sessions(run_root, tmp_path / "none.json")
        if summary.session_id == session_id
    )
    assert session.role == expected_role
    assert session.repo == "owner/repo"


def test_registry_enriches_repo_and_identity(run_root: Path, tmp_path: Path):
    registry = tmp_path / "sessions.json"
    registry.write_text(
        json.dumps(
            {
                "sessions": {
                    "sh_coadvisor_owner__repo_0": {
                        "role": "coadvisor",
                        "repo": "owner/repo",
                        "issue_number": None,
                        "identity": "ChemLitAgent",
                    }
                }
            }
        )
    )
    s = discover_sessions(run_root, registry)[0]
    assert s.repo == "owner/repo"
    assert s.identity == "ChemLitAgent"


def test_registry_status_used_while_runner_sidecar_is_missing(run_root: Path, tmp_path: Path):
    session_dir = run_root / "sh_coadvisor_owner__repo_0"
    (session_dir / "status.json").unlink()
    registry = tmp_path / "sessions.json"
    registry.write_text(json.dumps({"sessions": {session_dir.name: {"status": "starting"}}}))
    assert discover_sessions(run_root, registry)[0].status == "starting"


@pytest.mark.parametrize("terminal_status", ["stopped", "crashed"])
def test_terminal_registry_status_overrides_stale_runner_status(
    run_root: Path, tmp_path: Path, terminal_status: str
):
    session_id = "sh_coadvisor_owner__repo_0"
    registry = tmp_path / "sessions.json"
    registry.write_text(json.dumps({"sessions": {session_id: {"status": terminal_status}}}))
    assert discover_sessions(run_root, registry)[0].status == terminal_status


def test_matching_crash_sidecar_keeps_error_detail(run_root: Path, tmp_path: Path):
    session_dir = run_root / "sh_coadvisor_owner__repo_0"
    (session_dir / "status.json").write_text(json.dumps({
        "status": "crashed", "detail": "connection refused",
    }))
    registry = tmp_path / "sessions.json"
    registry.write_text(json.dumps({"sessions": {session_dir.name: {"status": "crashed"}}}))
    summary = discover_sessions(run_root, registry)[0]
    assert summary.status == "crashed"
    assert summary.status_detail == "connection refused"


@pytest.mark.parametrize(
    ("live_cost", "live_tokens", "expected_cost", "expected_tokens"),
    [(0.25, 10, 1.25, 110), (2.0, 200, 2.0, 200)],
)
def test_discover_sessions_includes_banked_usage_without_double_counting(
    run_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    live_cost: float,
    live_tokens: int,
    expected_cost: float,
    expected_tokens: int,
):
    monkeypatch.setenv("SCIENCEHANDS_PERSIST_CONVERSATIONS", "1")
    session_dir = run_root / "sh_coadvisor_owner__repo_0"
    (session_dir / "usage.json").write_text(json.dumps({"combined": {
        "cost": live_cost, "prompt_tokens": live_tokens, "completion_tokens": live_tokens,
    }}))
    registry = tmp_path / "sessions.json"
    registry.write_text(json.dumps({"sessions": {session_dir.name: {
        "banked_cost": 1.0,
        "banked_tokens": {"prompt_tokens": 100, "completion_tokens": 100},
    }}}))
    summary = discover_sessions(run_root, registry)[0]
    assert summary.cost == pytest.approx(expected_cost)
    assert summary.prompt_tokens == expected_tokens
    assert summary.completion_tokens == expected_tokens


def test_load_turns_splits_and_classifies(run_root: Path):
    conv = run_root / "sh_coadvisor_owner__repo_0" / "agent_conversations" / "abc123"
    turns = load_turns(conv)
    assert [t.kind for t in turns] == [TURN_INITIAL, TURN_FOLLOWUP]
    first, second = turns
    assert first.trigger["kind"] == "discussion_comment"
    assert first.trigger["repo"] == "owner/repo"
    assert first.trigger["number"] == "#2"
    assert first.trigger["actor"] == "alice"
    assert first.action_count == 1
    assert first.observation_count == 1
    assert first.responses == ["done"]
    assert first.sections == ["Current Trigger", "Discussion Comment"]
    assert second.trigger["kind"] == "issue_comment"
    assert second.trigger["actor"] == "bob"
    assert second.responses == []


def test_turn_timeline_preserves_action_observation_and_message_order(run_root: Path):
    events = run_root / "sh_coadvisor_owner__repo_0" / "agent_conversations" / "abc123" / "events"
    _event(events, 7, {"kind": "ActionEvent", "tool_name": "shell", "tool_call_id": "call1",
                        "summary": "inspect", "action": {"command": "echo <script> ghp_" + "a" * 36}})
    _event(events, 8, {"kind": "ObservationEvent", "tool_name": "shell", "tool_call_id": "call1",
                        "observation": {"content": [{"type": "text", "text": "result <img>"}]}})
    _event(events, 9, _agent_message("finished"))
    turn = load_turns(events.parent)[1]
    action, observation, message = turn.timeline[-3:]
    assert [entry.kind for entry in turn.timeline] == ["action", "action", "observation", "message"]
    assert action.tool_call_id == observation.tool_call_id == "call1"
    assert "ghp_" not in action.content
    assert "result <img>" in observation.content
    assert message.content == "finished"


def test_tokens_in_prompt_text_are_scrubbed(run_root: Path):
    conv = run_root / "sh_coadvisor_owner__repo_0" / "agent_conversations" / "abc123"
    _event(
        conv / "events",
        7,
        _user_message("New event: **issue_comment**\nleaked ghp_" + "a" * 36),
    )
    leaked = load_turns(conv)[2].prompt
    assert "ghp_" not in leaked
    assert "[REDACTED_GH_TOKEN]" in leaked


def test_corrupt_and_empty_dirs_are_tolerated(run_root: Path, tmp_path: Path):
    conv = run_root / "sh_coadvisor_owner__repo_0" / "agent_conversations" / "abc123"
    (conv / "events" / "event-00009-bad.json").write_text("{not json")
    (run_root / "sh_cosolver_owner__repo__issue3").mkdir()
    sessions = discover_sessions(run_root, tmp_path / "none.json")
    assert [s.session_id for s in sessions] == ["sh_coadvisor_owner__repo_0"]
    assert len(load_turns(conv)) == 2


def test_session_order_is_stable_across_new_activity(run_root: Path, tmp_path: Path):
    other = run_root / "sh_cosolver_owner__repo__issue3" / "agent_conversations" / "c1"
    (other / "events").mkdir(parents=True)
    _event(other / "events", 1, _user_message(INITIAL_PROMPT))
    before = [s.session_id for s in discover_sessions(run_root, tmp_path / "none.json")]
    first = run_root / before[0]
    os.utime(next(first.glob("agent_conversations/*/events")), (1, 1))
    for path in run_root.glob(f"{before[-1]}/agent_conversations/*/events"):
        os.utime(path)
    after = [s.session_id for s in discover_sessions(run_root, tmp_path / "none.json")]
    assert before == after == sorted(before)


def test_reset_selects_active_conversation_even_when_archived_is_newer(run_root: Path, tmp_path: Path):
    session_dir = run_root / "sh_coadvisor_owner__repo_0"
    conv_root = session_dir / "agent_conversations"
    conversation_state.write_state(conv_root, epoch=1)
    active_id = uuid.uuid5(
        uuid.NAMESPACE_URL,
        conversation_state.conversation_key(session_dir.name, 1),
    ).hex
    active_events = conv_root / active_id / "events"
    active_events.mkdir(parents=True)
    _event(active_events, 0, _user_message("New event: **issue_comment**\nIssue/PR: #8"))
    _event(active_events, 1, {
        "kind": "ConversationStateUpdateEvent",
        "key": "execution_status", "value": "finished",
    })
    archived_events = conv_root / "abc123" / "events"
    _event(archived_events, 7, {
        "kind": "ConversationStateUpdateEvent",
        "key": "execution_status", "value": "error",
    })
    future = active_events.stat().st_mtime + 60
    os.utime(archived_events, (future, future))
    sessions = discover_sessions(run_root, tmp_path / "missing_registry.json")
    assert sessions[0].conv_dir == active_events.parent
    assert sessions[0].turn_count == 1
    assert sessions[0].execution_status == "finished"
    assert sessions[0].execution_label == "finished (no observed progress)"
    assert sessions[0].conversation_note == "Current conversation"


def test_archive_discovery_qualifies_sessions_by_task_and_lists_legacy(tmp_path: Path, run_root: Path):
    archive = tmp_path / "bench"
    source = run_root / "sh_coadvisor_owner__repo_0"
    import shutil
    for slug in ("first", "second"):
        task = archive / slug
        task.mkdir(parents=True)
        (task / "result.json").write_text(json.dumps({"repo": "owner/repo", "status": "completed"}))
        shutil.copytree(source, task / "agent_sessions" / source.name)
    legacy = archive / "legacy"
    legacy.mkdir()
    (legacy / "result.json").write_text(json.dumps({"repo": "owner/repo", "status": "completed"}))
    summaries = discover_archive_sessions(archive)
    assert all(
        s.conversation_note == "Archived conversation"
        for s in summaries if s.conv_dir is not None
    )
    assert {s.session_id for s in summaries} == {
        "first:sh_coadvisor_owner__repo_0", "second:sh_coadvisor_owner__repo_0", "legacy:(unavailable)",
    }
    assert next(s for s in summaries if s.task == "legacy").conversation_note == "Agent events unavailable"
