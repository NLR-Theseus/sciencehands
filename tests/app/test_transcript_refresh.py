"""Transcripts refresh on a timer, and skip the write when nothing changed.

A long-running agent sends no messages for hours (issue #84), so a transcript that
only updated on an outbox action would show stale steps for the whole task. Refresh
runs on its own interval in the daemon's poll loop — which makes the unchanged-body
check load-bearing: most cycles have nothing new, and a PATCH per session per cycle
would be API traffic for nothing.
"""

from __future__ import annotations

import json
from pathlib import Path
import uuid
import subprocess
from types import SimpleNamespace

import pytest

from sciencehands.app import transcript as t
from sciencehands.app.role_config import load_transcripts_enabled


class _Registry:
    def __init__(self, sessions):
        self.sessions = sessions


def _session(tmp_path, session_id="sh_cosolver_o__r__issue7", repo="o/r", issue=7):
    workspace = tmp_path / session_id
    workspace.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(
        session_id=session_id, repo=repo, workspace_dir=str(workspace),
        role=SimpleNamespace(value="cosolver"),
        status=SimpleNamespace(value="running"), issue_number=issue,
    )


@pytest.fixture(autouse=True)
def _clear_cache(monkeypatch):
    t._CACHE.clear()
    t._SOURCE_ISSUE_STATE_CACHE.clear()
    t._TRANSCRIPT_CLEANUP_CACHE.clear()
    t._TRANSCRIPT_CLEANUP_RETRY_AT.clear()

    def fake_gh(args, timeout=30):
        if args[:2] == ["issue", "view"]:
            return subprocess.CompletedProcess(args, 0, '{"state":"OPEN"}', "")
        if args[:2] == ["issue", "list"]:
            return subprocess.CompletedProcess(args, 0, "[]", "")
        raise AssertionError(f"Unexpected gh command: {args}")

    monkeypatch.setattr(t, "gh", fake_gh)
    yield
    t._CACHE.clear()
    t._SOURCE_ISSUE_STATE_CACHE.clear()
    t._TRANSCRIPT_CLEANUP_CACHE.clear()
    t._TRANSCRIPT_CLEANUP_RETRY_AT.clear()


@pytest.fixture
def writes(monkeypatch):
    """Record every upsert instead of touching GitHub."""
    calls = []

    def fake_upsert(repo, **kw):
        calls.append(kw)
        body = t.render(
            role=kw["role"], session_id=kw["session_id"],
            messages=kw["messages"], steps=kw["steps"], status=kw.get("status", ""),
            conversation_status=kw.get("conversation_status", ""),
            conversation_detail=kw.get("conversation_detail", ""),
            previous_conversation_failure=kw.get("previous_conversation_failure", ""),
        )
        previous = kw.get("previous_body")
        if previous is not None and t._body_without_timestamp(previous) == t._body_without_timestamp(body):
            return kw.get("issue_number"), previous
        return kw.get("issue_number") or 101, body

    monkeypatch.setattr(t, "upsert", fake_upsert)
    return calls


def _mgr(*sessions):
    return SimpleNamespace(registry=_Registry({s.session_id: s for s in sessions}))


def _in_memory_github(
    monkeypatch, *open_issues, source_issue_states=None, source_issue_errors=None
):
    """Run transcript refresh against a stateful, in-memory issue list."""
    issues = {
        issue["number"]: {**issue, "state": "open"}
        for issue in open_issues
    }
    source_issue_states = source_issue_states or {}
    source_issue_errors = source_issue_errors or {}

    def fake_gh(args, timeout=30):
        if args[:2] == ["issue", "view"]:
            number = int(args[2])
            if number in source_issue_errors:
                error = source_issue_errors[number]
                if isinstance(error, Exception):
                    raise error
                return subprocess.CompletedProcess(args, 1, "", error)
            state = source_issue_states.get(number, "open")
            return subprocess.CompletedProcess(
                args, 0, json.dumps({"state": state.upper()}), ""
            )
        if args[:2] == ["issue", "list"]:
            visible = [issue for issue in issues.values() if issue["state"] == "open"]
            return subprocess.CompletedProcess(args, 0, json.dumps(visible), "")
        if args[:2] == ["issue", "close"]:
            issues[int(args[2])]["state"] = "closed"
            return subprocess.CompletedProcess(args, 0, "", "")
        if args[:2] == ["label", "create"]:
            return subprocess.CompletedProcess(args, 0, "", "")
        if args[:2] == ["issue", "create"]:
            number = max(issues, default=0) + 1
            title = args[args.index("--title") + 1]
            body_path = args[args.index("--body-file") + 1]
            issues[number] = {
                "number": number,
                "title": title,
                "body": Path(body_path).read_text(),
                "state": "open",
            }
            return subprocess.CompletedProcess(
                args, 0, f"https://github.com/o/r/issues/{number}\n", ""
            )
        if args[:3] == ["api", "-X", "PATCH"]:
            number = int(args[3].rsplit("/", 1)[1])
            body_path = next(
                arg[len("body=@"):] for arg in args if arg.startswith("body=@")
            )
            issues[number]["body"] = Path(body_path).read_text()
            issues[number]["state"] = "open"
            return subprocess.CompletedProcess(args, 0, "", "")
        raise AssertionError(f"Unexpected gh command: {args}")

    monkeypatch.setattr(t, "gh", fake_gh)
    return issues


# ---- what gets refreshed --------------------------------------------------


def test_a_session_with_messages_is_published(tmp_path, writes):
    s = _session(tmp_path)
    t.save_messages(Path(s.workspace_dir), [t.Message("a", "b", "k", "hi", 1.0)])

    assert t.refresh_all(_mgr(s)) == 1
    assert writes[0]["parent_issue"] == 7, "the transcript links to the issue it is about"


def _conversation(workspace):
    from sciencehands.app import conversation_state as cs

    conv = workspace / cs.CONVERSATIONS_DIRNAME / uuid.uuid5(
        uuid.NAMESPACE_URL, cs.conversation_key(workspace.name, 0)
    ).hex
    (conv / "events").mkdir(parents=True)
    return conv


def test_publish_reports_execution_failure_even_when_runner_turn_completed(
    tmp_path, writes,
):
    from sciencehands.app.conversation_health import ConversationHealth, record_outcome

    session = _session(tmp_path)
    workspace = Path(session.workspace_dir)
    conv = _conversation(workspace)
    (workspace / "status.json").write_text(json.dumps({
        "status": "idle", "detail": "agent turn complete",
    }))
    record_outcome(conv, ConversationHealth(
        execution_status="error", detail="provider rejected request",
    ))

    assert t.publish(session.session_id, session)
    assert writes[-1]["status"] == "idle — agent turn complete"
    assert writes[-1]["conversation_status"] == "error (no observed progress)"
    assert writes[-1]["conversation_detail"] == "provider rejected request"

    record_outcome(conv, ConversationHealth(
        execution_status="stuck", detail="new failure detail",
    ))
    assert t.publish(session.session_id, session), "execution changes must update the body"
    assert writes[-1]["conversation_status"] == "stuck (no observed progress)"


@pytest.mark.parametrize("terminal", ["stopped", "crashed"])
def test_publish_preserves_terminal_registry_override(tmp_path, writes, terminal):
    session = _session(tmp_path)
    session.status.value = terminal
    workspace = Path(session.workspace_dir)
    t.save_messages(workspace, [t.Message("a", "b", "k", "hi", 1.0)])
    (workspace / "status.json").write_text(json.dumps({
        "status": "idle", "detail": "stale successful turn",
    }))
    assert t.publish(session.session_id, session)
    assert writes[-1]["status"] == terminal
    assert writes[-1]["conversation_status"] == "unknown (no observed progress)"


def test_publish_does_not_report_archived_error_as_current_health(tmp_path, writes):
    from sciencehands.app import conversation_state as cs
    from sciencehands.app.conversation_health import ConversationHealth, record_outcome

    session = _session(tmp_path)
    workspace = Path(session.workspace_dir)
    archived = _conversation(workspace)
    record_outcome(archived, ConversationHealth(
        execution_status="error", detail="previous conversation failure",
    ))
    cs.write_state(workspace / cs.CONVERSATIONS_DIRNAME, epoch=1)
    t.save_messages(workspace, [t.Message("a", "b", "k", "new epoch", 1.0)])
    assert t.publish(session.session_id, session)
    assert writes[-1]["conversation_status"] == "unknown (no observed progress)"
    assert writes[-1]["conversation_detail"] == ""
    assert writes[-1]["previous_conversation_failure"] == (
        f"{archived.name}: error (no observed progress)"
    )


@pytest.mark.parametrize("active_status", ["unknown", "error", "running"])
def test_publish_previous_failure_only_until_active_progress(
    tmp_path, writes, active_status,
):
    from sciencehands.app import conversation_state as cs
    from sciencehands.app.conversation_health import ConversationHealth, record_outcome

    session = _session(tmp_path)
    workspace = Path(session.workspace_dir)
    archived = _conversation(workspace)
    record_outcome(archived, ConversationHealth(execution_status="error"))
    cs.write_state(workspace / cs.CONVERSATIONS_DIRNAME, epoch=1)
    active = workspace / cs.CONVERSATIONS_DIRNAME / uuid.uuid5(
        uuid.NAMESPACE_URL, cs.conversation_key(workspace.name, 1)
    ).hex
    (active / "events").mkdir(parents=True)
    if active_status == "running":
        (active / "events" / "event-00000-action.json").write_text(json.dumps({
            "kind": "ActionEvent",
        }))
    record_outcome(active, ConversationHealth(execution_status=active_status))
    t.save_messages(workspace, [t.Message("a", "b", "k", "new epoch", 1.0)])

    assert t.publish(session.session_id, session)
    assert writes[-1]["conversation_status"].startswith(active_status)
    note = writes[-1]["previous_conversation_failure"]
    assert bool(note) == (active_status == "unknown")
    if note:
        assert archived.name in note
        assert "error" in note


def test_a_session_with_steps_but_no_messages_is_published(tmp_path, writes):
    """The case that was missing: a coadvisor answering a discussion request by
    itself does minutes of real work and never messages another agent. Gating on
    messages alone meant its transcript never appeared — which is #84 exactly."""
    s = _session(tmp_path, "sh_coadvisor_o__r_0", issue=None)
    (Path(s.workspace_dir) / t.STEPS_FILENAME).write_text("Step 1: read the discussion\n")

    assert t.refresh_all(_mgr(s)) == 1
    assert writes[0]["messages"] == []
    assert writes[0]["parent_issue"] is None, "a repo-scoped coadvisor has no parent issue"


def test_the_knob_turns_it_off_entirely(tmp_path, writes):
    s = _session(tmp_path)
    t.save_messages(Path(s.workspace_dir), [t.Message("a", "b", "k", "hi", 1.0)])

    assert t.refresh_all(_mgr(s), enabled=False) == 0
    assert writes == []


def test_new_steps_produce_a_write_even_with_no_new_messages(tmp_path, writes):
    """The #84 case: the agent is working, not talking."""
    s = _session(tmp_path)
    ws = Path(s.workspace_dir)
    t.save_messages(ws, [t.Message("a", "b", "k", "hi", 1.0)])
    t.refresh_all(_mgr(s))

    (ws / t.STEPS_FILENAME).write_text("a brand new step\n")
    assert t.refresh_all(_mgr(s)) == 1


def test_an_unchanged_transcript_is_not_rewritten(tmp_path, writes):
    s = _session(tmp_path)
    t.save_messages(Path(s.workspace_dir), [t.Message("a", "b", "k", "hi", 1.0)])

    assert t.refresh_all(_mgr(s)) == 1
    assert t.refresh_all(_mgr(s)) == 0, "nothing changed, so no API write"


def test_the_issue_number_is_cached_so_later_refreshes_skip_the_lookup(tmp_path, writes):
    s = _session(tmp_path)
    t.save_messages(Path(s.workspace_dir), [t.Message("a", "b", "k", "hi", 1.0)])
    t.refresh_all(_mgr(s))

    (Path(s.workspace_dir) / t.STEPS_FILENAME).write_text("new step\n")
    t.refresh_all(_mgr(s))

    assert writes[-1]["issue_number"] == 101


def test_a_closed_source_issue_closes_its_transcript_without_reopening_it(
    tmp_path, monkeypatch
):
    session = _session(tmp_path)
    t.save_messages(
        Path(session.workspace_dir),
        [t.Message("a", "b", "k", "work is done", 1.0)],
    )
    issues = _in_memory_github(
        monkeypatch,
        {
            "number": 88,
            "body": t._session_tag(session.session_id) + "\ntranscript",
        },
        source_issue_states={7: "closed"},
    )

    assert t.refresh_all(_mgr(session)) == 0

    assert issues[88]["state"] == "closed"
    assert len(issues) == 1, "a closed source Issue must not create another transcript"


def test_closed_source_and_transcript_cleanup_are_not_repeated(
    tmp_path, monkeypatch
):
    session = _session(tmp_path)
    t.save_messages(
        Path(session.workspace_dir),
        [t.Message("a", "b", "k", "work is done", 1.0)],
    )
    issues = _in_memory_github(
        monkeypatch,
        {
            "number": 88,
            "body": t._session_tag(session.session_id) + "\ntranscript",
        },
        source_issue_states={7: "closed"},
    )
    calls = {"view": 0, "list": 0}
    original = t.gh

    def counted(args, timeout=30):
        if args[:2] == ["issue", "view"]:
            calls["view"] += 1
        elif args[:2] == ["issue", "list"]:
            calls["list"] += 1
        return original(args, timeout=timeout)

    monkeypatch.setattr(t, "gh", counted)

    assert t.refresh_all(_mgr(session)) == 0
    assert t.refresh_all(_mgr(session)) == 0

    assert issues[88]["state"] == "closed"
    assert calls == {"view": 1, "list": 1}


def test_open_source_state_is_cached_until_its_ttl_expires(
    tmp_path, monkeypatch
):
    session = _session(tmp_path)
    t.save_messages(
        Path(session.workspace_dir),
        [t.Message("a", "b", "k", "work continues", 1.0)],
    )
    calls = 0
    original = t.gh

    def counted(args, timeout=30):
        nonlocal calls
        if args[:2] == ["issue", "view"]:
            calls += 1
        return original(args, timeout=timeout)

    now = [1000.0]
    monkeypatch.setattr(t, "gh", counted)
    monkeypatch.setattr(t.time, "time", lambda: now[0])

    t.refresh_all(_mgr(session))
    now[0] += 60
    t.refresh_all(_mgr(session))
    assert calls == 1

    now[0] += t.SOURCE_ISSUE_STATE_TTL_S
    t.refresh_all(_mgr(session))
    assert calls == 2


def test_reopened_source_issue_can_reopen_and_later_close_transcript(
    tmp_path, monkeypatch
):
    session = _session(tmp_path)
    t.save_messages(
        Path(session.workspace_dir),
        [t.Message("a", "b", "k", "work continues", 1.0)],
    )
    source_states = {7: "closed"}
    issues = _in_memory_github(
        monkeypatch,
        {
            "number": 88,
            "body": t._session_tag(session.session_id) + "\ntranscript",
        },
        source_issue_states=source_states,
    )
    now = [1000.0]
    monkeypatch.setattr(t.time, "time", lambda: now[0])

    t.refresh_all(_mgr(session))
    assert issues[88]["state"] == "closed"

    source_states[7] = "open"
    now[0] += t.SOURCE_ISSUE_STATE_TTL_S + 1
    t.refresh_all(_mgr(session))
    reopened = [issue for issue in issues.values() if issue["state"] == "open"]
    assert len(reopened) == 1

    source_states[7] = "closed"
    now[0] += t.SOURCE_ISSUE_STATE_TTL_S + 1
    t.refresh_all(_mgr(session))
    assert all(issue["state"] == "closed" for issue in issues.values())


@pytest.mark.parametrize(
    "error",
    [
        "gh: Not Found (HTTP 404)",
        "gh: HTTP 410",
        "gh: Could not resolve to an issue with the number of 7.",
        RuntimeError("gh: Not Found (HTTP 404)"),
        RuntimeError("gh: HTTP 410"),
        RuntimeError("gh: Could not resolve to an issue with the number of 7."),
    ],
)
def test_an_unconfirmed_source_issue_does_not_close_its_transcript(
    tmp_path, monkeypatch, error
):
    session = _session(tmp_path)
    t.save_messages(
        Path(session.workspace_dir),
        [t.Message("a", "b", "k", "work is done", 1.0)],
    )
    issues = _in_memory_github(
        monkeypatch,
        {
            "number": 88,
            "body": t._session_tag(session.session_id) + "\ntranscript",
        },
        source_issue_errors={7: error},
    )

    assert t.refresh_all(_mgr(session)) == 0

    assert issues[88]["state"] == "open"


def test_an_unavailable_source_issue_does_not_close_its_transcript(
    tmp_path, monkeypatch
):
    session = _session(tmp_path)
    t.save_messages(
        Path(session.workspace_dir),
        [t.Message("a", "b", "k", "work continues", 1.0)],
    )
    issues = _in_memory_github(
        monkeypatch,
        {
            "number": 88,
            "body": t._session_tag(session.session_id) + "\ntranscript",
        },
        source_issue_errors={7: "gh: Resource not accessible by integration (HTTP 403)"},
    )

    assert t.refresh_all(_mgr(session)) == 0

    assert issues[88]["state"] == "open"


def test_a_new_epoch_closes_only_the_superseded_transcript(tmp_path, monkeypatch):
    session = _session(tmp_path)
    session.status = SimpleNamespace(value="stopped")
    workspace = Path(session.workspace_dir)
    from sciencehands.app import conversation_state as cs

    conv = workspace / cs.CONVERSATIONS_DIRNAME
    conv.mkdir(parents=True, exist_ok=True)
    cs.record_reset(conv)
    issues = _in_memory_github(
        monkeypatch,
        {
            "number": 88,
            "body": t._session_tag(session.session_id) + "\nold transcript",
        },
        {
            "number": 89,
            "body": t._session_tag(session.session_id, 1) + "\ncurrent transcript",
        },
    )

    assert t.refresh_all(_mgr(session)) == 0

    assert issues[88]["state"] == "closed"
    assert issues[89]["state"] == "open"


# ---- isolation ------------------------------------------------------------


def test_one_failing_session_does_not_stop_the_others(tmp_path, monkeypatch, capsys):
    good, bad = _session(tmp_path, "sh_good", "o/r", 1), _session(tmp_path, "sh_bad", "o/r", 2)
    for s in (good, bad):
        t.save_messages(Path(s.workspace_dir), [t.Message("a", "b", "k", "hi", 1.0)])

    def flaky(repo, **kw):
        if kw["session_id"] == "sh_bad":
            raise RuntimeError("API is down")
        return 7, "body"

    monkeypatch.setattr(t, "upsert", flaky)

    assert t.refresh_all(_mgr(bad, good)) == 1
    assert "publish failed" in capsys.readouterr().out


# ---- the timestamp must not defeat change detection -----------------------


def test_the_updated_timestamp_is_excluded_from_comparison(tmp_path):
    """It is worth showing — it says whether the daemon is alive — but including it
    in the comparison would make every single refresh a write."""
    a = t.render(role="cosolver", session_id="x", messages=[], steps=[], updated_at=1000)
    b = t.render(role="cosolver", session_id="x", messages=[], steps=[], updated_at=9999)

    assert a != b
    assert t._body_without_timestamp(a) == t._body_without_timestamp(b)


# ---- the config knob ------------------------------------------------------


def test_transcripts_default_to_on():
    assert load_transcripts_enabled({}, Path("role.yaml")) is True


def test_a_nonsense_value_fails_loudly_at_startup():
    with pytest.raises(SystemExit, match="not a boolean"):
        load_transcripts_enabled({"transcripts": "sometimes"}, Path("role.yaml"))


# ---- the coadvisor's transcript opens at launch -----------------------------


def test_an_idle_coadvisor_still_gets_a_transcript(tmp_path, writes):
    """Someone who just started the daemon or reset the repo expects to find it.

    It must not wait for a particular trigger: a mention, a new issue, a discussion
    comment or a heartbeat can each be the coadvisor's first activity.
    """
    s = _session(tmp_path, "sh_coadvisor_o__r_0", issue=None)
    s.role = SimpleNamespace(value="coadvisor")

    assert t.refresh_all(_mgr(s)) == 1
    assert writes[0]["units"] == [] and writes[0]["steps"] == []


def test_an_idle_cosolver_still_waits_for_activity(tmp_path, writes):
    """Short-lived and many: an issue per launch that did nothing is clutter."""
    s = _session(tmp_path, "sh_cosolver_o__r__issue7")

    assert t.refresh_all(_mgr(s)) == 0
    assert writes == []


def test_a_stopped_idle_coadvisor_does_not_open_one(tmp_path, writes):
    s = _session(tmp_path, "sh_coadvisor_o__r_0", issue=None)
    s.role = SimpleNamespace(value="coadvisor")
    s.status = SimpleNamespace(value="stopped")

    assert t.refresh_all(_mgr(s)) == 0


def test_the_empty_state_does_not_name_a_particular_trigger():
    """Any trigger can come first; the placeholder must not imply a heartbeat."""
    body = t.render(role="coadvisor", session_id="s", messages=[], units=[])

    assert "No agent activity recorded yet" in body
    assert "heartbeat" not in body.lower()


def test_launching_a_coadvisor_publishes_immediately(monkeypatch):
    from sciencehands.app.session_manager import SessionManager

    published = []
    monkeypatch.setattr(t, "publish", lambda sid, sess, **k: published.append(sid) or True)
    mgr = SessionManager(max_cosolvers=1, transcripts_enabled=True)

    for role, sid in (("coadvisor", "sh_coadvisor_o__r_0"), ("cosolver", "sh_cosolver_o__r__issue1")):
        mgr._open_transcript_at_launch(SimpleNamespace(session_id=sid, role=SimpleNamespace(value=role)))

    assert published == ["sh_coadvisor_o__r_0"]


def test_launch_publishing_respects_the_off_switch(monkeypatch):
    from sciencehands.app.session_manager import SessionManager

    monkeypatch.setattr(t, "publish", lambda *a, **k: pytest.fail("transcripts are off"))
    mgr = SessionManager(max_cosolvers=1)  # default: off

    mgr._open_transcript_at_launch(
        SimpleNamespace(session_id="sh_coadvisor_o__r_0", role=SimpleNamespace(value="coadvisor"))
    )


def test_a_publish_failure_never_fails_the_launch(monkeypatch):
    from sciencehands.app.session_manager import SessionManager

    def boom(*a, **k):
        raise RuntimeError("GitHub is down")

    monkeypatch.setattr(t, "publish", boom)
    mgr = SessionManager(max_cosolvers=1, transcripts_enabled=True)

    mgr._open_transcript_at_launch(
        SimpleNamespace(session_id="sh_coadvisor_o__r_0", role=SimpleNamespace(value="coadvisor"))
    )
