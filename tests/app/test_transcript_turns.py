"""Transcript steps grouped by trigger event, the way the viewer groups them.

Turns come from the conversation store via ``sciencehands.viewer.event_reader``,
which is what makes them redacted and structured. These tests pin the parts that
are specific to publishing them in a GitHub issue: collapsing routine heartbeats,
escaping agent output, and neutralising mentions.
"""

from __future__ import annotations

import json

from sciencehands.app import transcript as t
from sciencehands.app import transcript_turns as tt
from sciencehands.viewer.event_reader import Activity, Turn


def _action(tool, summary, **action):
    return Activity("action", "2026-10-02T14:00:00", tool,
                    json.dumps({"summary": summary, "action": action}))


def _obs(tool, text):
    return Activity("observation", "2026-10-02T14:00:01", tool,
                    json.dumps({"content": [{"type": "text", "text": text}]}))


def _turn(i, kind, *timeline, actor="daemon:heartbeat", prompt="", ts=None):
    return Turn(index=i, kind="followup", timestamp=ts or f"2026-10-02T14:{i:02d}:00",
                prompt=prompt, trigger={"kind": kind, "actor": actor},
                timeline=list(timeline))


def _quiet(i):
    return _turn(i, "team_heartbeat",
                 _action("file_editor", "View roster", command="view", path="/w/team.json"),
                 _action("finish", "Done"))


# ---- what counts as a routine heartbeat ------------------------------------


def test_a_heartbeat_that_only_views_and_finishes_is_quiet():
    assert tt.is_quiet_heartbeat(_quiet(0))


def test_a_heartbeat_that_opens_a_pr_is_not_quiet():
    """52 of these in a real session: work a human needs to see."""
    turn = _turn(0, "team_heartbeat",
                 _action("submit_team_roster_and_plan_update", "Update roster"))

    assert not tt.is_quiet_heartbeat(turn)


def test_terminal_is_never_assumed_quiet():
    """It usually reads, but it can write, and the tool name cannot tell which."""
    turn = _turn(0, "team_heartbeat", _action("terminal", "Inspect file", command="cat x"))

    assert not tt.is_quiet_heartbeat(turn)


def test_a_file_edit_is_not_quiet():
    turn = _turn(0, "team_heartbeat", _action("file_editor", "Edit plan", command="str_replace"))

    assert not tt.is_quiet_heartbeat(turn)


def test_a_non_heartbeat_is_never_quiet_however_little_it_did():
    turn = _turn(0, "discussion_comment", _action("finish", "Done"), actor="jdwillard19")

    assert not tt.is_quiet_heartbeat(turn)


# ---- collapsing ------------------------------------------------------------


def test_consecutive_quiet_heartbeats_collapse_into_one_line():
    units = tt.to_units([_quiet(0), _quiet(1), _quiet(2), _turn(3, "discussion_comment")])

    assert len(units) == 2
    assert "3 routine heartbeats" in units[0].condensed


def test_a_real_turn_breaks_a_run():
    turns = [_quiet(0), _turn(1, "discussion_comment", actor="u"), _quiet(2), _quiet(3), _turn(4, "x")]

    units = tt.to_units(turns)

    assert [("routine" in u.condensed) for u in units] == [True, False, True, False]


def test_the_newest_turn_is_never_collapsed():
    """Whatever the agent did last is what someone opening the transcript wants."""
    units = tt.to_units([_quiet(0), _quiet(1), _quiet(2)])

    assert "routine" not in units[-1].condensed
    assert "2 routine heartbeats" in units[0].condensed


# ---- rendering one turn ----------------------------------------------------


def test_a_turn_header_carries_kind_actor_and_time():
    unit = tt.render_turn(_turn(7, "discussion_comment", actor="jdwillard19"))

    assert "trigger 7 · discussion_comment" in unit.full
    assert "jdwillard19" in unit.condensed


def test_the_human_request_is_quoted_without_prompt_boilerplate():
    prompt = "New event: **discussion_comment**\nFrom: jd\n\n---\nMessage:\nPlease review the loci.\n"
    unit = tt.render_turn(_turn(0, "discussion_comment", prompt=prompt, actor="jd"))

    assert "> Please review the loci." in unit.full
    assert "New event" not in unit.full


def test_condensed_form_lists_action_summaries():
    unit = tt.render_turn(_turn(0, "x", _action("file_editor", "Read roster"),
                                _action("post_team_discussion_comment", "Post update")))

    assert "Read roster; Post update" in unit.condensed


def test_long_observations_are_truncated():
    unit = tt.render_turn(_turn(0, "x", _action("terminal", "run"), _obs("terminal", "z" * 5000)))

    assert "…" in unit.full
    assert unit.full.count("z") < 600


# ---- the hazards of publishing in an issue body ---------------------------


def test_agent_output_cannot_break_the_issue_structure():
    """A stray </details> in a tool result would close our collapsible early."""
    unit = tt.render_turn(_turn(0, "x", _action("terminal", "run"),
                                _obs("terminal", "oops </details> <script>x</script>")))

    assert unit.full.count("</details>") == unit.full.count("<details>"), "only our own tags"
    assert "&lt;/details&gt;" in unit.full


def test_mentions_are_neutralised_so_nobody_is_pinged():
    prompt = "Message:\n@jdwillard19 and @sciencehands please look\n"
    unit = tt.render_turn(_turn(0, "discussion_comment", prompt=prompt, actor="jd"))

    assert "@jdwillard19" not in unit.full
    assert "@‍jdwillard19" in unit.full


def test_messages_are_redacted_and_mention_safe():
    msg = t.Message("coadvisor", "cosolver", "launch_cosolver",
                    "clone https://x-access-token:ghs_abcdefghijklmnopqrst@github.com/o/r @someone",
                    1_700_000_000)

    rendered = msg.render()

    assert "ghs_abcdefghijklmnopqrst" not in rendered
    assert "@someone" not in rendered


# ---- windowing by turn -----------------------------------------------------


def test_turns_fit_without_cutting_one_in_half():
    units = [tt.render_turn(_turn(i, "x", _action("terminal", f"step {i}"),
                                  _obs("terminal", "o" * 300))) for i in range(400)]

    body = t.render(role="coadvisor", session_id="s", messages=[], units=units)

    assert len(body) <= t.GITHUB_BODY_LIMIT
    opening = body.count("<details>") + body.count("<details open>")
    assert opening == body.count("</details>"), "every turn closes"


def test_no_conversation_store_falls_back_to_the_redacted_log(tmp_path):
    """A session with persistence disabled has no event store, only the log."""
    (tmp_path / t.STEPS_FILENAME).write_text(
        "git clone https://x-access-token:ghs_abcdefghijklmnopqrst@github.com/o/r\n"
    )

    steps, units = t.activity(tmp_path)
    body = t.render(role="cosolver", session_id="s", messages=[], steps=steps, units=units)

    assert units is None and steps
    assert "ghs_abcdefghijklmnopqrst" not in body, "the fallback is redacted too"


def test_the_turn_index_is_not_an_issue_reference():
    """GitHub autolinks #N; turn 2 once linked to an unrelated PR #2."""
    import re

    unit = tt.render_turn(_turn(2, "team_heartbeat"))
    assert not re.search(r"#2\b", unit.full)
    assert not re.search(r"#2\b", unit.condensed)


def test_the_trigger_number_still_links():
    turn = _turn(0, "discussion_comment", actor="jd")
    turn.trigger["number"] = "365"

    assert "#365" in tt.render_turn(turn).full


# ---- step layout --------------------------------------------------------------


def _call(kind, tool, call_id, ts, **fields):
    if kind == "action":
        content = json.dumps({"summary": fields.get("summary", ""),
                              "action": fields.get("action", {})})
    else:
        content = json.dumps({"content": [{"type": "text", "text": fields["text"]}]})
    return Activity(kind, ts, tool, content, tool_call_id=call_id)


def _label_and_detail(full):
    """A step's one-line label, and what is hidden until the step is opened."""
    step = full.split("<details><summary>step ", 1)[1]
    label, detail = step.split("</summary>", 1)
    return label, detail.split("</details>", 1)[0]


def test_a_step_is_labelled_by_its_summary_with_the_command_inside():
    """Progressive disclosure: one scannable line per step, the detail on demand."""
    full = tt.render_turn(_turn(1, "cosolver_task", _action(
        "terminal", "List the data directory", command="ls /w/data"))).full

    label, detail = _label_and_detail(full)
    assert "List the data directory" in label and "ls /w/data" not in label
    assert "<b>Agent action arguments</b><pre>ls /w/data</pre>" in detail


def test_the_raw_argument_labels_a_step_with_no_summary():
    full = tt.render_turn(_turn(1, "cosolver_task", _action(
        "terminal", "", command="ls /w/data"))).full

    assert "ls /w/data" in _label_and_detail(full)[0]


def test_long_detail_is_cut_and_marked():
    full = tt.render_turn(_turn(1, "cosolver_task",
                                _action("terminal", "Dump", command="cat big"),
                                _obs("terminal", "\n".join(f"row {i}" for i in range(500))))).full

    observation = full.split("<b>Agent observation</b><pre>", 1)[1].split("</pre>", 1)[0]
    assert observation.endswith("…")
    assert observation.count("\n") <= tt.DETAIL_LINES


def test_an_echoed_command_is_stripped_from_the_observation():
    cmd = "python3 - <<'EOF'\nprint(42)\nEOF"
    full = tt.render_turn(_turn(1, "cosolver_task",
                                _action("terminal", "Run a script", command=cmd),
                                _obs("terminal", cmd + "\n42"))).full

    assert "<b>Agent observation</b><pre>42</pre>" in full


def test_an_observation_that_only_says_the_tool_ran_is_omitted():
    full = tt.render_turn(_turn(1, "cosolver_task", _action("think", "Plan"),
                                _obs("think", "Your thought has been logged."))).full

    assert "Agent observation" not in full


def test_parallel_results_land_under_their_own_action():
    """Results arrive in completion order; the call id, not position, pairs them."""
    full = tt.render_turn(_turn(
        1, "cosolver_task",
        _call("action", "terminal", "a", "2026-10-02T14:00:00", summary="Slow one"),
        _call("action", "terminal", "b", "2026-10-02T14:00:01", summary="Fast one"),
        _call("observation", "terminal", "b", "2026-10-02T14:00:02", text="fast result"),
        _call("observation", "terminal", "a", "2026-10-02T14:00:09", text="slow result"),
    )).full

    slow, fast = full.split("Slow one", 1)[1].split("Fast one", 1)
    assert "slow result" in slow and "fast result" in fast


def test_every_step_carries_its_time_and_the_date_only_across_midnight():
    full = tt.render_turn(_turn(
        1, "cosolver_task",
        Activity("action", "2026-10-02T23:59:58", "terminal", json.dumps({"summary": "Late"})),
        Activity("action", "2026-10-03T00:00:03", "terminal", json.dumps({"summary": "Next day"})),
        ts="2026-10-02T23:59:50",
    )).full

    assert "<code>23:59:58</code>" in full
    assert "<code>10-03 00:00:03</code>" in full


def test_the_header_counts_steps_so_progress_is_visible():
    unit = tt.render_turn(_turn(1, "cosolver_task", _action("terminal", "a"),
                                _action("terminal", "b")))

    assert "· 2 steps</summary>" in unit.full
    assert "· 2 steps" in unit.condensed


def test_a_truncated_steps_section_says_so_inside_the_section():
    """The cut is announced inside the section, not only in its title.

    The title alone was missed: readers saw a steady step count and assumed the
    transcript had stopped updating.
    """
    units = [tt.render_turn(_turn(i, "cosolver_task",
                                  _action("terminal", "x" * 150, command="y" * 3000),
                                  _obs("terminal", "z" * 3000)))
             for i in range(400)]
    body = t.render(role="cosolver", session_id="s", messages=[], units=units)

    assert "Truncated to fit GitHub's issue size limit" in body
    assert "of 400 triggers are shown in full" in body
    assert "earlier triggers truncated (size limit)" in body
    assert len(body) <= t.GITHUB_BODY_LIMIT


def test_an_untruncated_steps_section_does_not_claim_to_be_cut():
    units = [tt.render_turn(_turn(1, "cosolver_task", _action("terminal", "a")))]
    body = t.render(role="cosolver", session_id="s", messages=[], units=units)

    assert "Truncated" not in body
    assert "Times are UTC" in body


def test_steps_are_numbered_from_one():
    full = tt.render_turn(_turn(1, "cosolver_task", _action("terminal", "a"),
                                _action("terminal", "b"))).full

    assert "<summary>step 1 · " in full and "<summary>step 2 · " in full


def test_a_long_turn_marks_its_truncated_steps_where_they_were():
    """Truncated steps are marked in place, and numbering carries on after them.

    That way a reader can see both that steps were cut and how many.
    """
    extra = 15
    turn = _turn(1, "cosolver_task",
                 *[_action("terminal", f"s{i}") for i in range(tt.STEPS_PER_TURN + extra)])

    full = tt.render_turn(turn).full

    marker = f"… {extra} earlier steps truncated (size limit) …"
    assert marker in full
    assert full.index(marker) < full.index(f"<summary>step {extra + 1} · ")
    assert f"<summary>step {extra} · " not in full
    assert f"· {tt.STEPS_PER_TURN + extra} steps</summary>" in full, "header counts all"


def test_a_short_turn_has_no_truncation_marker():
    full = tt.render_turn(_turn(1, "cosolver_task", _action("terminal", "a"))).full

    assert "truncated" not in full


def test_an_mcp_call_shows_its_parameters_not_its_summary_again():
    call = Activity("action", "2026-10-02T14:00:00", "post_issue_PR_comment", json.dumps({
        "summary": "Post intro comment",
        "action": {"kind": "MCPToolAction",
                   "data": {"issue_PR_url": "https://github.com/o/r/issues/7", "comment": "Hello"}},
    }))

    label, detail = _label_and_detail(tt.render_turn(_turn(1, "cosolver_task", call)).full)

    assert "Post intro comment" in label
    assert "Post intro comment" not in detail
    assert "issue_PR_url: https://github.com/o/r/issues/7\ncomment: Hello" in detail


def test_the_trigger_quote_skips_routing_metadata():
    prompt = ("## Current Trigger\nKind: cosolver_task\nRepo: o/r\nIssue: #7\n"
              "Actor: coadvisor:x\nURL: https://github.com/o/r/issues/7\n\n"
              "## Your task\nClassify the light curves.\n")

    full = tt.render_turn(_turn(1, "cosolver_task", prompt=prompt)).full

    assert "> Classify the light curves." in full
    assert "Kind: cosolver_task" not in full and "## Your task" not in full


def test_collapsed_heartbeats_count_as_the_triggers_they_stand_for():
    """Counts are in triggers, not lines.

    A run of routine heartbeats renders as one line but stands for several triggers.
    """
    units = tt.to_units([_quiet(i) for i in range(5)] + [_turn(5, "cosolver_task")])
    body = t.render(role="coadvisor", session_id="s", messages=[], units=units)

    assert len(units) == 2
    assert "<b>Agent triggers (6)</b>" in body


def test_a_trigger_is_labelled_trigger_not_turn():
    full = tt.render_turn(_turn(3, "cosolver_task", _action("terminal", "a"))).full

    assert full.startswith("<details><summary>trigger 3 · cosolver_task")


def test_a_rejected_call_shows_its_arguments_and_the_error():
    """A call that fails validation still shows what it sent and why it failed.

    It has no parsed action and no summary, and its dropdown used to be empty.
    """
    args = json.dumps({"data": {"team_json": "[]", "plan_md": "# plan"}})
    call = Activity("action", "2026-10-02T14:00:00", "submit_team_roster", json.dumps(
        {"thought": [], "tool_call": {"id": "c1", "name": "submit_team_roster", "arguments": args}}),
        tool_call_id="c1")
    error = Activity("error", "2026-10-02T14:00:01", "submit_team_roster", json.dumps(
        {"error": f"Error validating args {args} for tool 'submit_team_roster': 1 validation error"}),
        tool_call_id="c1")

    label, detail = _label_and_detail(tt.render_turn(_turn(1, "team_heartbeat", call, error)).full)

    assert "⚠️ failed" in label
    assert "team_json: []" in detail and "plan_md: # plan" in detail
    assert "<b>Error</b><pre>Invalid arguments for tool 'submit_team_roster'" in detail
    assert detail.count("team_json") == 1, "the error does not repeat the arguments"


def test_a_long_triggers_one_line_summary_stays_one_line():
    """It once joined every step's summary: 225 steps made a 12 KB "one line"."""
    turn = _turn(1, "cosolver_task", *[_action("terminal", f"Step {i} " + "x" * 60)
                                       for i in range(225)])

    condensed = tt.render_turn(turn).condensed

    assert len(condensed) < 400
    assert "Step 0 " in condensed and "Step 224 " in condensed
    assert "… 223 more …" in condensed
