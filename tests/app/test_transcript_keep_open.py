"""A transcript stays open for the life of its conversation, and only that long.

Closed by a person mid-conversation: the next write reopens it. Deleted: a
replacement is opened rather than retrying a number that will never work again.
Reset: a new epoch gets a new issue, and the old one is never revived.
"""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from sciencehands.app import transcript as t


def _proc(rc=0, out="", err=""):
    return subprocess.CompletedProcess([], rc, out, err)


@pytest.fixture
def calls(monkeypatch):
    """Record every gh invocation and answer from a script."""
    log, script = [], []

    def fake_gh(args, cwd=None, timeout=30, quiet=False):
        log.append(args)
        return script.pop(0) if script else _proc()

    import sciencehands.github as gh_mod

    monkeypatch.setattr(gh_mod, "gh", fake_gh)
    return SimpleNamespace(log=log, script=script)


# ---- the write itself ------------------------------------------------------


def test_every_write_also_reopens(calls):
    assert t._write_body("o/r", 5, "body") == t.WRITE_OK

    args = calls.log[0]
    assert args[:4] == ["api", "-X", "PATCH", "repos/o/r/issues/5"]
    assert "state=open" in args, "one call sets the body AND keeps it open"


def test_the_body_never_lands_in_argv(calls):
    """common.run logs argv to the daemon log; a 60 KB body there was the
    pollution reported in testing."""
    t._write_body("o/r", 5, "SECRET-LOOKING BODY TEXT")

    assert not any("SECRET-LOOKING" in a for a in calls.log[0])
    assert any(a.startswith("body=@") for a in calls.log[0])


def test_a_deleted_issue_is_reported_as_gone(calls):
    calls.script.append(_proc(1, "", "gh: Not Found (HTTP 404)"))

    assert t._write_body("o/r", 5, "b") == t.WRITE_GONE


def test_other_failures_are_not_mistaken_for_deletion(calls):
    calls.script.append(_proc(1, "", "gh: Server Error (HTTP 502)"))

    assert t._write_body("o/r", 5, "b") == t.WRITE_FAILED


# ---- upsert's response to each outcome -------------------------------------


def test_a_deleted_transcript_is_replaced(monkeypatch):
    """Before this, the dead number stayed recorded and the session never
    published again — silently."""
    outcomes = iter([t.WRITE_GONE, t.WRITE_OK])
    monkeypatch.setattr(t, "_write_body", lambda repo, n, body: next(outcomes))
    monkeypatch.setattr(t, "create_transcript_issue", lambda *a, **k: 99)

    number, body = t.upsert("o/r", role="coadvisor", session_id="s",
                            messages=[], steps=["x"], issue_number=5)

    assert number == 99


def test_a_transient_failure_does_not_open_a_duplicate(monkeypatch):
    created = []
    monkeypatch.setattr(t, "_write_body", lambda repo, n, body: t.WRITE_FAILED)
    monkeypatch.setattr(t, "create_transcript_issue", lambda *a, **k: created.append(1) or 99)

    assert t.upsert("o/r", role="coadvisor", session_id="s",
                    messages=[], steps=["x"], issue_number=5) == (None, None)
    assert created == [], "a 502 is not a reason to open a second transcript"


# ---- idle sessions ---------------------------------------------------------


def test_an_idle_transcript_is_rewritten_periodically_so_it_reopens(tmp_path, monkeypatch):
    """An unchanged body is normally skipped — which would leave a closed
    transcript closed for as long as its session stays idle."""

    ws = tmp_path / "sh_coadvisor_o__r_0"
    ws.mkdir()
    t.save_messages(ws, [t.Message("a", "b", "k", "hi", 1.0)])
    session = SimpleNamespace(
        repo="o/r", workspace_dir=str(ws), issue_number=None,
        role=SimpleNamespace(value="coadvisor"), status=SimpleNamespace(value="running"),
    )
    mgr = SimpleNamespace(registry=SimpleNamespace(sessions={"sh_coadvisor_o__r_0": session}))

    previous = []

    def fake_upsert(repo, **kw):
        previous.append(kw["previous_body"])
        return 7, "same body"

    monkeypatch.setattr(t, "upsert", fake_upsert)
    t._CACHE.clear()
    clock = [1_000.0]
    monkeypatch.setattr(t.time, "time", lambda: clock[0])

    t.refresh_all(mgr)                                   # first write
    clock[0] += 60
    t.refresh_all(mgr)                                   # unchanged: may skip
    clock[0] += t.KEEP_OPEN_INTERVAL_S
    t.refresh_all(mgr)                                   # interval elapsed: must write

    assert previous[1] == "same body", "within the interval, unchanged bodies skip"
    assert previous[2] is None, "after it, the write is forced — that reopens"
    t._CACHE.clear()


# ---- right after a reset ---------------------------------------------------


def test_empty_rather_than_none_so_the_old_log_is_not_used(monkeypatch, tmp_path):
    """None would fall back to _agent_steps.log, which still holds the pre-reset run."""
    from sciencehands.viewer import event_reader as er

    monkeypatch.setattr(er, "_newest_conv_dir", lambda d: (tmp_path, True))
    (tmp_path / t.STEPS_FILENAME).write_text("pre-reset step\n")

    steps, units = t.activity(tmp_path)

    assert units == [] and steps == []


def test_transcript_commands_stay_out_of_the_app_log(monkeypatch, capsys):
    """The daemon's stderr is the operator's app log, not an agent transport."""
    import subprocess

    from sciencehands.common import SUPPRESS_EVENTS_ENV

    monkeypatch.delenv(SUPPRESS_EVENTS_ENV, raising=False)
    monkeypatch.setattr("sciencehands.github.load_github_token", lambda: "")
    monkeypatch.setattr(subprocess, "run",
                        lambda *a, **k: subprocess.CompletedProcess(a, 0, "[]", ""))

    t._gh_json(["issue", "list", "--repo", "o/r"])

    assert "__OH_EVENT__" not in capsys.readouterr().err
