"""Agents must never be triggered by, or shown, their own transcripts.

A transcript quotes inter-agent messages verbatim. If one of those messages contains
"@sciencehands", the comment poller's condition — `mentioned or (labeled and not
self)` — fires on the mention branch *even for the bot's own comment*, and the daemon
opens a session about the transcript of a session. The heartbeat has a quieter
version of the same problem: transcripts update constantly, so they crowd out real
repo activity in the digest.
"""

from __future__ import annotations

from sciencehands.app import app, heartbeat
from sciencehands.app.transcript import LABEL


def _issue(number: int, *labels: str, body: str = "") -> dict:
    return {
        "number": number,
        "id": number,
        "body": body,
        "labels": [{"name": name} for name in labels],
    }


# ---- the predicate --------------------------------------------------------


def test_a_transcript_issue_is_recognised():
    assert app._is_transcript_issue(_issue(1, LABEL))


def test_an_ordinary_issue_is_not_a_transcript():
    assert not app._is_transcript_issue(_issue(1, "sciencehands", "bug"))


def test_a_malformed_label_entry_does_not_crash():
    """Payloads come from the API; a None in the list must not take the poller down."""
    assert not app._is_transcript_issue({"number": 1, "labels": [None, {}]})


# ---- the heartbeat digest -------------------------------------------------


def test_the_digest_helper_and_the_poller_helper_agree():
    """Two call sites, one rule — they must not drift apart."""
    for labels in ((LABEL,), ("sciencehands",), (), (LABEL, "bug")):
        item = _issue(1, *labels)
        assert heartbeat._is_transcript(item) == app._is_transcript_issue(item)


# ---- the loop this prevents -----------------------------------------------


# ---- messages appear on both ends of the conversation ----------------------
#
# Recorded only on the sender, a coadvisor -> cosolver delegation showed up on the
# coadvisor's transcript and never on the cosolver's — whose transcript is the one
# a reader opens to see what that cosolver was asked to do.

from types import SimpleNamespace

from sciencehands.app import actions
from sciencehands.app import transcript as tr


def _sess(sid, role, issue=None):
    return SimpleNamespace(session_id=sid, repo="o/r", issue_number=issue,
                           role=SimpleNamespace(value=role), workspace_dir=None)


def _record(monkeypatch, action_name, sender, recipients):
    landed = []
    monkeypatch.setattr(tr, "append_message",
                        lambda **kw: landed.append((kw["session_id"], kw["message"].body)))
    mgr = SimpleNamespace(registry=SimpleNamespace(sessions={sender.session_id: sender}))
    action = actions.AgentAction(action=action_name, session_id=sender.session_id,
                                 payload={"message": "investigate loci"})
    actions.record_for_transcript(action, mgr, dry_run=False, recipients=recipients)
    return landed


def test_a_delegation_lands_on_both_transcripts(monkeypatch):
    co, cos = _sess("sh_coadvisor", "coadvisor"), _sess("sh_cosolver_7", "cosolver", 7)

    landed = _record(monkeypatch, "message_cosolver", co, [cos])

    assert [sid for sid, _ in landed] == ["sh_coadvisor", "sh_cosolver_7"]


def test_a_rejected_delivery_records_only_the_sender(monkeypatch):
    """No recipient was reached, so no other transcript should claim the message."""
    co = _sess("sh_coadvisor", "coadvisor")

    landed = _record(monkeypatch, "launch_cosolver", co, [])

    assert [sid for sid, _ in landed] == ["sh_coadvisor"]


def test_one_failing_end_does_not_cost_the_other_its_copy(monkeypatch, capsys):
    co, cos = _sess("sh_coadvisor", "coadvisor"), _sess("sh_cosolver_7", "cosolver", 7)
    landed = []

    def flaky(**kw):
        if kw["session_id"] == "sh_coadvisor":
            raise RuntimeError("GitHub is down")
        landed.append(kw["session_id"])

    monkeypatch.setattr(tr, "append_message", flaky)
    mgr = SimpleNamespace(registry=SimpleNamespace(sessions={"sh_coadvisor": co}))
    actions.record_for_transcript(
        actions.AgentAction(action="message_cosolver", session_id="sh_coadvisor",
                            payload={"message": "x"}),
        mgr, dry_run=False, recipients=[cos],
    )

    assert landed == ["sh_cosolver_7"]


def test_the_dispatch_loop_records_after_delivery_with_the_handlers_recipients(monkeypatch):
    cos = _sess("sh_cosolver_7", "cosolver", 7)
    seen = []
    monkeypatch.setattr(actions, "_execute_message_cosolver", lambda a, m: [cos])
    monkeypatch.setattr(actions, "record_for_transcript",
                        lambda a, m, d, recipients=None: seen.append(recipients))

    actions.execute_actions(
        [actions.AgentAction(action="message_cosolver", session_id="sh_coadvisor")],
        session_mgr=SimpleNamespace(
            registry=SimpleNamespace(get_by_id=lambda _session_id: None)
        ),
        runner_script_path="x",
        dry_run=False,
    )

    assert seen == [[cos]]
