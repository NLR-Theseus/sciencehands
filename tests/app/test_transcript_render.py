"""The transcript body is a rolling window inside a hard API limit.

GitHub caps an issue body at 65,536 characters and one coadvisor run has produced a
251 KB step log, so the interesting behaviour is all in what gets dropped: the body
must stay under the cap, keep the newest material, never come back empty, and always
say how much is missing.
"""

from __future__ import annotations

from sciencehands.app import transcript as t


def _msg(body: str, n: int = 0) -> t.Message:
    return t.Message(
        sender="coadvisor", recipient="cosolver", kind="message_cosolver",
        body=body, timestamp=1_700_000_000 + n,
    )


def _render(messages=(), steps=(), **kw) -> str:
    return t.render(
        role="cosolver", session_id="sh_cosolver_x__issue42",
        messages=list(messages), steps=list(steps),
        updated_at=1_700_000_000, **kw,
    )


# ---- ordering: the thing #119 actually asked for ---------------------------


def test_messages_collapsible_comes_before_steps():
    body = _render(messages=[_msg("hello")], steps=["a step"])

    assert body.index("Agent-to-agent messages") < body.index("Agent steps")


def test_runner_and_conversation_status_are_separate_and_safe():
    token = "ghp_" + "a" * 36
    body = _render(
        status="idle — agent turn complete",
        conversation_status="error (no observed progress)",
        conversation_detail=f"<script>bad</script> @operator {token}",
        previous_conversation_failure=f"conv: <b>error</b> @operator {token}",
    )
    assert "**Runner status:** idle — agent turn complete" in body
    assert "**Conversation execution:** error (no observed progress)" in body
    assert "&lt;script&gt;bad&lt;/script&gt;" in body
    assert "<script>" not in body
    assert "@operator" not in body
    assert token not in body
    assert "**Previous conversation failure:** conv: &lt;b&gt;error&lt;/b&gt;" in body


def test_status_details_cannot_overflow_the_github_body_budget():
    body = _render(
        messages=[_msg("m" * 200_000)],
        steps=["s" * 200_000],
        status="<>&" * 100_000,
        conversation_status="<>&" * 100_000,
        conversation_detail="<>&" * 100_000,
        previous_conversation_failure="<>&" * 100_000,
    )
    assert len(body) <= t.GITHUB_BODY_LIMIT


def test_default_callers_do_not_gain_an_execution_status():
    assert "**Conversation execution:**" not in _render(status="running")


def test_upsert_forwards_execution_status_and_detail(monkeypatch):
    writes = []
    monkeypatch.setattr(
        t, "_write_body",
        lambda repo, number, body: writes.append(body) or t.WRITE_OK,
    )
    number, body = t.upsert(
        "owner/repo", role="cosolver", session_id="session",
        messages=[], steps=[], status="idle", issue_number=12,
        conversation_status="error (no observed progress)",
        conversation_detail="provider failed",
        previous_conversation_failure="previous: stuck",
    )
    assert number == 12
    assert writes == [body]
    assert "**Conversation execution:** error (no observed progress)" in body
    assert "**Execution detail:** provider failed" in body
    assert "**Previous conversation failure:** previous: stuck" in body


def test_messages_read_chronologically_oldest_first():
    body = _render(messages=[_msg("first", 0), _msg("second", 10)])

    assert body.index("first") < body.index("second")


# ---- the hard limit -------------------------------------------------------


def test_a_huge_transcript_still_fits_in_a_github_body():
    """The failure this guards is an API rejection, so it has to hold at any size."""
    body = _render(
        messages=[_msg("m" * 4_000, i) for i in range(100)],
        steps=["s" * 4_000 for _ in range(100)],
    )

    assert len(body) <= t.GITHUB_BODY_LIMIT


def test_messages_are_not_crowded_out_by_bulky_steps():
    """Steps are 40x the messages here; the reserved share is what protects #119."""
    body = _render(
        messages=[_msg("important message", i) for i in range(5)],
        steps=["s" * 10_000 for _ in range(50)],
    )

    assert body.count("important message") == 5


def test_dropping_is_announced_not_silent():
    body = _render(messages=[_msg("m" * 5_000, i) for i in range(50)])

    assert "earlier messages dropped" in body


def test_the_newest_material_survives():
    """Someone checking on a running agent wants now, not the beginning."""
    body = _render(messages=[_msg(f"MSG{i:03d} " + "x" * 5_000, i) for i in range(50)])

    assert "MSG049" in body
    assert "MSG000" not in body


def test_one_oversized_entry_is_truncated_rather_than_dropped():
    """Dropping it would render an empty section that explains nothing."""
    body = _render(messages=[_msg("y" * 200_000)])

    assert "truncated" in body
    assert len(body) <= t.GITHUB_BODY_LIMIT
    assert "yyy" in body, "some of the content must survive"


# ---- steps: newest raw, older condensed, oldest dropped -------------------


def test_steps_are_all_raw_when_they_fit():
    body = _render(steps=["line one\nline two\nline three"])

    assert "line two" in body, "raw steps keep every line"
    assert "first line only" not in body


def test_overflowing_steps_keep_the_newest_in_full():
    """What someone checking on a running agent wants is what it is doing now."""
    steps = [f"STEP{i:04d} header\n" + "detail line\n" * 40 for i in range(400)]

    body = _render(steps=steps)

    newest = body.index("STEP0399 header")
    assert "detail line" in body[newest:], "the newest step keeps its detail"


def test_older_steps_are_condensed_not_lost():
    """Condensing the old half keeps the shape of the session visible."""
    steps = [f"STEP{i:04d} header\n" + "detail line\n" * 40 for i in range(400)]

    body = _render(steps=steps)

    assert "first line only" in body
    summary = body[body.index("first line only"): body.index("in full ──")]
    assert "STEP" in summary and "detail line" not in summary


def test_a_huge_log_drops_the_oldest_and_says_so():
    steps = [f"STEP{i:05d}\n" + "x\n" * 50 for i in range(5_000)]

    body = _render(steps=steps)

    assert "not shown (size limit)" in body
    assert "STEP04999" in body and "STEP00000" not in body


def test_condensing_does_not_waste_budget_that_raw_detail_could_use():
    """The regression: a 92 KB log condensed wholesale rendered to 12 KB out of a
    64 KB budget. The window should fill most of the space it has."""
    steps = [f"STEP{i:04d}\n" + "some detail\n" * 20 for i in range(500)]

    body = _render(steps=steps)

    assert len(body) > 0.75 * t.GITHUB_BODY_LIMIT


def test_unused_message_budget_flows_to_steps():
    """A coadvisor working alone has no messages; its steps should get the room."""
    steps = [f"STEP{i:04d}\n" + "some detail\n" * 20 for i in range(500)]

    no_messages = _render(steps=steps)
    with_messages = _render(messages=[_msg("m" * 20_000, 0)], steps=steps)

    def raw_count(body):
        label = next(l for l in body.splitlines() if "<summary><b>Agent steps" in l)
        return int(label.split("newest ")[1].split(" ")[0])

    assert raw_count(no_messages) > raw_count(with_messages)


def test_one_enormous_newest_step_is_truncated_not_dropped():
    body = _render(steps=["older step", "z" * 200_000])

    assert "…truncated…" in body
    assert len(body) <= t.GITHUB_BODY_LIMIT


def test_steps_text_fits_its_budget_exactly():
    """The section headers count against the budget they live in."""
    steps = [f"S{i}\n" + "x\n" * 60 for i in range(2_000)]
    budget = 30_000

    window = t._fit_steps(steps, budget)

    assert len(window.text) <= budget


# ---- empties and idempotence ---------------------------------------------


def test_identical_input_renders_identically():
    """Lets the caller skip an API write when nothing changed."""
    a = _render(messages=[_msg("same")], steps=["same step"])
    b = _render(messages=[_msg("same")], steps=["same step"])

    assert a == b
