"""The per-session store: messages accumulate on the host, steps come from the log.

Both live under the session workspace so a daemon restart or a resumed session
continues the same transcript rather than starting a new one.
"""

from __future__ import annotations


from sciencehands.app import transcript as t


def _msg(body: str, n: int = 0) -> t.Message:
    return t.Message("coadvisor", "cosolver", "message_cosolver", body, 1_700_000_000 + n)


# ---- messages -------------------------------------------------------------


def test_messages_round_trip(tmp_path):
    t.save_messages(tmp_path, [_msg("first", 0), _msg("second", 1)])

    loaded = t.load_messages(tmp_path)

    assert [m.body for m in loaded] == ["first", "second"]
    assert loaded[0].sender == "coadvisor" and loaded[0].kind == "message_cosolver"


def test_a_corrupt_store_reads_as_empty_rather_than_raising(tmp_path):
    """Transcripts are observability; a bad file must not take a session down."""
    (tmp_path / t.STORE_FILENAME).write_text("{not json")

    assert t.load_messages(tmp_path) == []


# ---- steps ----------------------------------------------------------------


def test_steps_split_on_blank_lines(tmp_path):
    (tmp_path / t.STEPS_FILENAME).write_text("step one\ndetail\n\nstep two\n")

    assert len(t.read_steps(tmp_path)) == 2


def test_only_the_tail_of_a_huge_log_is_read(tmp_path):
    """A 251 KB log has been seen in practice and the renderer drops the oldest
    material anyway, so reading all of it would be waste on every poll cycle."""
    log = tmp_path / t.STEPS_FILENAME
    log.write_text("".join(f"OLD{i}\n\n" for i in range(20_000)) + "NEWEST\n")

    steps = t.read_steps(log.parent, tail_bytes=2_000)

    assert any("NEWEST" in s for s in steps)
    assert not any("OLD0\n" == s for s in steps), "the head must not be read"


def test_a_partial_first_line_is_discarded(tmp_path):
    """Seeking into the middle of a line would otherwise emit a fragment."""
    log = tmp_path / t.STEPS_FILENAME
    log.write_text("aaaaaaaaaaaaaaaaaaaa\n\nbbbbbbbbbbbbbbbbbbbb\n\nlast entry\n")

    steps = t.read_steps(log.parent, tail_bytes=30)

    assert all("aaa" not in s for s in steps)


# ---- the issue number has to be persisted, not re-derived ------------------


def test_the_issue_number_round_trips(tmp_path):
    t.save_issue_number(tmp_path, 362)

    assert t.load_issue_number(tmp_path) == 362


def test_recording_the_number_does_not_lose_messages(tmp_path):
    t.save_messages(tmp_path, [_msg("keep me")])

    t.save_issue_number(tmp_path, 7)

    assert [m.body for m in t.load_messages(tmp_path)] == ["keep me"]
    assert t.load_issue_number(tmp_path) == 7


def test_saving_messages_does_not_lose_the_number(tmp_path):
    """The bug this guards: a message arriving after creation re-ran the lookup,
    `gh issue list` lagged behind the new issue, and a SECOND issue was opened."""
    t.save_issue_number(tmp_path, 362)

    t.save_messages(tmp_path, [_msg("a message")])

    assert t.load_issue_number(tmp_path) == 362


def test_the_older_bare_list_format_still_loads(tmp_path):
    """Stores written before the number was added are plain JSON lists."""
    (tmp_path / t.STORE_FILENAME).write_text(
        '[{"sender":"a","recipient":"b","kind":"k","body":"legacy","timestamp":1.0}]'
    )

    assert [m.body for m in t.load_messages(tmp_path)] == ["legacy"]
    assert t.load_issue_number(tmp_path) is None, "no number recorded in that format"


# ---- a transcript belongs to one conversation ------------------------------
#
# `reset-repo` bumps every session's conversation epoch AND closes every issue. The
# store survived the reset, so the transcript kept being edited into the closed
# issue — invisible to anyone looking at open issues. Observed live: #367 closed at
# 17:13 by the reset, still being edited at 17:56.


def _bump_epoch(workspace):
    from sciencehands.app import conversation_state as cs

    conv = workspace / cs.CONVERSATIONS_DIRNAME
    conv.mkdir(parents=True, exist_ok=True)
    cs.record_reset(conv)


def test_a_reset_forgets_the_old_transcript_issue(tmp_path):
    t.save_issue_number(tmp_path, 367)

    _bump_epoch(tmp_path)

    assert t.load_issue_number(tmp_path) is None, "a fresh issue must be opened"


def test_a_reset_starts_the_message_history_over(tmp_path):
    """The old messages belong to a conversation that no longer exists."""
    t.save_messages(tmp_path, [_msg("from the old conversation")])

    _bump_epoch(tmp_path)

    assert t.load_messages(tmp_path) == []


def test_a_store_written_before_epochs_counts_as_epoch_zero(tmp_path):
    """Sessions never reset must keep their existing issue after this upgrade."""
    (tmp_path / t.STORE_FILENAME).write_text('{"issue_number": 12, "messages": []}')

    assert t.load_issue_number(tmp_path) == 12


# ---- the lookup must not find the previous epoch's issue -------------------


def test_epoch_zero_keeps_the_original_tag():
    assert t._session_tag("s") == "<!-- sciencehands:session s -->"


def test_tags_from_different_epochs_never_match_each_other():
    """The lookup searches bodies by substring; a match across epochs would
    resume editing the old conversation's issue."""
    tags = [t._session_tag("sh_coadvisor_x_0", e) for e in range(3)]

    for i, a in enumerate(tags):
        for j, b in enumerate(tags):
            assert (a in b) == (i == j)


def test_lookups_only_consider_open_issues(monkeypatch):
    seen = []
    monkeypatch.setattr(t, "_gh_json", lambda args, default=None: seen.append(args) or [])

    t.find_transcript_issue("o/r", "s", 1)
    t._find_by_title("o/r", "title")

    for args in seen:
        assert args[args.index("--state") + 1] == "open", args
