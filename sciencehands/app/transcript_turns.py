"""Agent steps for a transcript, grouped by trigger event the way the viewer groups them.

The runner's ``_agent_steps.log`` is terminal output: box-drawing rules, a token
line repeated after every action, and headers that come apart from their content
when split on blank lines. It is also unredacted — it carries git clone URLs with
the App installation token in them. The conversation event store has none of
those problems, and ``sciencehands.viewer.event_reader`` already reads it into
*turns* (one trigger and everything the agent did about it) with secrets scrubbed.
This module renders those turns into GitHub markdown.

Divergences from the viewer, all forced by the destination being a 64 KB issue body
anyone in the repo can read rather than localhost HTML:

* Observations are truncated, not shown in full.
* Heartbeats that did nothing visible collapse into one line per run, because the
  coadvisor spends almost all of its turns on them and they bury the real work.
* Everything is HTML-escaped (agent output can contain ``</details>``) and
  ``@mentions`` are neutralised, so quoting a trigger never pings anyone.
"""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Sequence

#: Tools whose use has no effect outside the agent. A heartbeat made only of these
#: is routine; anything else (a roster PR, a discussion post, a shell command) is
#: work a human may want to see. `terminal` is deliberately absent: it usually
#: reads, but it can write, and the tool name alone cannot tell which.
QUIET_TOOLS = {"finish", "think"}
QUIET_FILE_COMMANDS = {"view"}
HEARTBEAT_KIND = "team_heartbeat"

#: Per-entry truncation inside a turn rendered in full. The action and observation
#: text sits inside a collapsed step, so it can be longer than a scannable line —
#: but it still counts toward the 64 KB body, so it is capped in both characters
#: and lines.
OBSERVATION_CHARS = 600
ACTION_CHARS = 600
DETAIL_LINES = 12
#: The step's one-line label: the agent's own summary of the action.
STEP_LABEL_CHARS = 160
#: Steps shown per turn; earlier ones are replaced by a marker in their place. A
#: long turn (a cosolver's work session runs to dozens of steps) would otherwise be
#: too big to show in full at all and drop straight to its one-line summary.
STEPS_PER_TURN = 20
TRIGGER_LINES = 4


@dataclass
class Unit:
    """One renderable block: a trigger, or a run of collapsed heartbeats."""

    full: str
    condensed: str
    timestamp: str
    #: Triggers this block stands for, so truncation counts are in triggers.
    triggers: int = 1


def load(session_dir: Path):
    """Turns for a session, or None when it has no readable conversation store.

    None (rather than []) tells the caller to fall back to the step log: a session
    run with ``SCIENCEHANDS_PERSIST_CONVERSATIONS=0`` has no event store at all.
    """
    try:
        from sciencehands.viewer import event_reader as er

        conv_dir, archived = er._newest_conv_dir(session_dir)
        if conv_dir is None:
            return None
        if archived:
            # A reset bumped the epoch and the new conversation has recorded no
            # events yet, so the reader is offering the previous one. That belongs
            # to the closed transcript; the new one starts empty. [] rather than
            # None — None would fall back to the step log, which still holds the
            # pre-reset run.
            return []
        return er.load_turns(conv_dir)
    except Exception:
        return None


# ---- escaping --------------------------------------------------------------

_MENTION = re.compile(r"@(?=[A-Za-z0-9])")


def safe(text: str) -> str:
    """Escape for an issue body: no HTML injection, no notifications.

    A zero-width joiner after ``@`` stops GitHub linking — and pinging — the name,
    while it still reads as a mention to a human.
    """
    return _MENTION.sub("@‍", html.escape(text or "", quote=False))


def _one_line(text: str, limit: int) -> str:
    flat = " ".join((text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


# ---- reading one turn ------------------------------------------------------


def _action_params(data: dict) -> dict:
    """The call's parameters: the parsed action, else the raw tool-call arguments.

    A call whose arguments fail validation is recorded with no parsed ``action``
    (and no summary), only the ``tool_call`` the model sent. MCP tools nest their
    parameters one level down, under ``data``.
    """
    action = data.get("action") if isinstance(data.get("action"), dict) else None
    if action is None:
        raw = (data.get("tool_call") or {}).get("arguments") if isinstance(
            data.get("tool_call"), dict) else None
        try:
            action = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            action = {"arguments": raw}
        action = action if isinstance(action, dict) else {}
    if isinstance(action.get("data"), dict):
        action = action["data"]
    return action


def _action_parts(activity) -> tuple[str, str, Optional[str]]:
    """(tool, summary, short argument) for an action activity."""
    try:
        data = json.loads(activity.content)
    except (TypeError, ValueError):
        data = {}
    summary = data.get("summary") or ""
    if isinstance(summary, list):
        summary = " ".join(str(s) for s in summary)
    action = _action_params(data)
    # The most telling argument per tool: for file_editor `command` is just the
    # verb ("view") and the path is what says anything; for terminal it is the
    # command line itself.
    keys = ("path", "command") if activity.label == "file_editor" else (
        "command", "path", "query", "message", "text", "body"
    )
    arg = None
    for key in keys:
        value = action.get(key)
        if isinstance(value, str) and value.strip():
            arg = value
            break
    return activity.label or "action", str(summary), arg


def _observation_text(activity) -> str:
    try:
        data = json.loads(activity.content)
    except (TypeError, ValueError):
        return activity.content or ""
    if isinstance(data, dict):
        parts = [
            c.get("text", "")
            for c in (data.get("content") or [])
            if isinstance(c, dict) and c.get("type") == "text"
        ]
        if parts:
            return "\n".join(parts)
    return json.dumps(data, default=str)


def kind_of(turn) -> str:
    return turn.trigger.get("kind") or turn.kind


def is_quiet_heartbeat(turn) -> bool:
    """A heartbeat that did nothing anyone outside the agent could see."""
    if kind_of(turn) != HEARTBEAT_KIND:
        return False
    for activity in turn.timeline:
        if activity.kind != "action":
            continue
        tool, _summary, _arg = _action_parts(activity)
        if tool in QUIET_TOOLS:
            continue
        if tool == "file_editor":
            try:
                command = (json.loads(activity.content).get("action") or {}).get("command")
            except (TypeError, ValueError, AttributeError):
                command = None
            if command in QUIET_FILE_COMMANDS:
                continue
        return False
    return True


def _when(timestamp: str) -> str:
    """``2026-10-02T14:26:55.123`` → ``10-02 14:26``."""
    ts = (timestamp or "").replace("T", " ")
    return ts[5:16] if len(ts) >= 16 else ts


_TRIGGER_METADATA = re.compile(
    r"^(Kind|Repo|Issue|Issue/PR|Actor|From|Author|URL|Discussion comment node id): "
)


def _trigger_excerpt(turn) -> List[str]:
    """The human request that started a turn, without the prompt boilerplate."""
    if kind_of(turn) == HEARTBEAT_KIND:
        return []
    body = turn.prompt or ""
    marker = "\nMessage:\n"
    if marker in body:
        body = body.split(marker, 1)[1]
    # Routing metadata the turn header already shows, and section headings.
    lines = [
        ln for ln in body.splitlines()
        if ln.strip() and not ln.startswith("#") and not _TRIGGER_METADATA.match(ln)
    ][:TRIGGER_LINES]
    return [_one_line(ln, 200) for ln in lines]


def _header(turn) -> str:
    # "trigger N", not "#N": GitHub autolinks any #N to issue/PR N, so the trigger's
    # position in the conversation would link to an unrelated old PR. The trigger's
    # own number below keeps its # because that one IS an issue reference.
    bits = [f"trigger {turn.index}", kind_of(turn)]
    number = turn.trigger.get("number")
    if number:
        bits.append(str(number) if str(number).startswith("#") else f"#{number}")
    actor = turn.trigger.get("actor")
    if actor:
        bits.append(actor)
    bits.append(_when(turn.timestamp))
    return safe(" · ".join(bits))


#: Observations that say only that the tool ran. Shown, they double a step's height
#: and tell the reader nothing.
_EMPTY_OBSERVATIONS = {"Your thought has been logged."}
_TOOL_RAN_PREFIX = re.compile(r"^\[Tool '[^']*' executed\.\]\s*")


def _clock(timestamp: str, day: str) -> str:
    """``HH:MM:SS``, with the date only when the step is not on the turn's day."""
    ts = (timestamp or "").replace("T", " ")
    if len(ts) < 19:
        return ts
    return ts[11:19] if ts[5:10] == day else ts[5:19]


def _action_detail(activity) -> str:
    """What the action actually did, for its collapsed body.

    The telling argument for tools that have one (the command line, the path);
    otherwise every parameter as ``name: value``, which is how an MCP call like
    ``post_issue_PR_comment`` shows what it posted and where. Never the summary:
    that is already the step's label.
    """
    _tool, _summary, arg = _action_parts(activity)
    if arg and activity.label in ("terminal", "file_editor"):
        return arg
    try:
        action = _action_params(json.loads(activity.content))
    except (TypeError, ValueError, AttributeError):
        return arg or ""
    params = [
        f"{key}: {value}"
        for key, value in action.items()
        if key not in ("kind", "summary", "security_risk") and value not in (None, "", [], {})
    ]
    return "\n".join(params) or arg or ""


def _clip(text: str, chars: int, lines: int = DETAIL_LINES) -> str:
    """Text cut to at most ``lines`` lines and ``chars`` characters, marked when cut."""
    kept = (text or "").strip().splitlines()
    cut = len(kept) > lines
    out = "\n".join(kept[:lines])
    if len(out) > chars:
        out, cut = out[: chars - 1], True
    return out + ("\n…" if cut else "")


def _observation_text_for(text: str, arg: Optional[str]) -> str:
    """An observation minus what its action already says."""
    text = _TOOL_RAN_PREFIX.sub("", text.strip())
    # A terminal observation opens by echoing a multi-line command (any heredoc),
    # which would repeat the command the action already shows.
    if arg and text.startswith(arg.strip()):
        text = text[len(arg.strip()):].strip()
    return "" if text in _EMPTY_OBSERVATIONS else text


def _error_text(activity) -> str:
    """The SDK's error for a rejected call, without the arguments it repeats."""
    try:
        text = str(json.loads(activity.content).get("error") or "")
    except (TypeError, ValueError, AttributeError):
        text = activity.content or ""
    # "Error validating args {...the whole call...} for tool 'x': N validation errors"
    marker = " for tool '"
    if text.startswith("Error validating args") and marker in text:
        text = "Invalid arguments" + text[text.index(marker):]
    return text


def _steps(turn) -> List[dict]:
    """The turn's timeline as steps: one action, the observation that answers it.

    Observations pair with their action by tool-call id, so parallel tool calls
    whose results arrive out of order still land under the right step.
    """
    steps: List[dict] = []
    by_call: dict = {}
    for activity in turn.timeline:
        if activity.kind == "action":
            tool, summary, arg = _action_parts(activity)
            step = {"ts": activity.timestamp, "tool": tool, "summary": summary,
                    "arg": arg, "detail": _action_detail(activity),
                    "observation": "", "error": "", "message": None}
            steps.append(step)
            if activity.tool_call_id:
                by_call[activity.tool_call_id] = step
        elif activity.kind == "observation":
            step = by_call.get(activity.tool_call_id) or (steps[-1] if steps else None)
            if step is not None and step["message"] is None:
                step["observation"] = _observation_text_for(
                    _observation_text(activity), step["arg"])
        elif activity.kind == "error":
            step = by_call.get(activity.tool_call_id) or (steps[-1] if steps else None)
            if step is not None and step["message"] is None:
                step["error"] = _error_text(activity)
        elif activity.kind == "message":
            steps.append({"ts": activity.timestamp, "message": activity.content})
    return steps


def _step_lines(turn) -> List[str]:
    """Each step as its own collapsible: a one-line label, the detail inside.

    Progressive disclosure: opening a turn shows one line per step (time, tool,
    what the agent said it was doing); opening a step shows the action it took and
    what came back. ``<pre>`` rather than a code fence, because the text is
    HTML-escaped and a fence would print the entities literally.
    """
    day = (turn.timestamp or "").replace("T", " ")[5:10]
    steps = _steps(turn)
    hidden = max(0, len(steps) - STEPS_PER_TURN)
    lines: List[str] = []
    if hidden:
        noun = "step" if hidden == 1 else "steps"
        lines.append(f"<p><i>… {hidden} earlier {noun} truncated (size limit) …</i></p>")
    for number, step in enumerate(steps[hidden:], start=hidden + 1):
        when = safe(_clock(step["ts"], day))
        if step.get("message") is not None:
            lines.append(f"<p>step {number} · <code>{when}</code> · 💬 <b>Agent message:</b> "
                         f"{safe(_one_line(step['message'], 400))}</p>")
            continue
        label = step["summary"] or step["arg"] or "(no summary)"
        if step["error"]:
            label = f"⚠️ failed · {label}"
        lines.append(f"<details><summary>step {number} · <code>{when}</code> · "
                     f"<code>{safe(step['tool'])}</code> · "
                     f"{safe(_one_line(label, STEP_LABEL_CHARS))}</summary>")
        lines.append("<blockquote>")
        action = step["detail"]
        if action:
            lines.append(f"<b>Agent action arguments</b><pre>{safe(_clip(action, ACTION_CHARS))}</pre>")
        if step["observation"]:
            lines.append(f"<b>Agent observation</b><pre>"
                         f"{safe(_clip(step['observation'], OBSERVATION_CHARS))}</pre>")
        if step["error"]:
            lines.append(f"<b>Error</b><pre>{safe(_clip(step['error'], OBSERVATION_CHARS))}</pre>")
        lines.append("</blockquote></details>")
    return lines


def _gist(summaries: Sequence[str]) -> str:
    """A trigger's steps in one short line: how it started and how it ended.

    Joining every step's summary made a 225-step trigger's "one line" 12 KB long.
    """
    if len(summaries) <= 2:
        return "; ".join(summaries)
    return f"{summaries[0]}; … {len(summaries) - 2} more …; {summaries[-1]}"


def render_turn(turn) -> Unit:
    """A turn as a collapsible block (full) and as a single summary line."""
    excerpt = _trigger_excerpt(turn)
    count = len(_steps(turn))
    noun = "step" if count == 1 else "steps"
    header = f"{_header(turn)} · {count} {noun}"
    full_lines = [f"<details><summary>{header}</summary>", ""]
    if excerpt:
        full_lines += [f"> {safe(ln)}" for ln in excerpt] + [""]
    full_lines += _step_lines(turn) or ["_No agent activity recorded._"]
    full_lines += ["", "</details>"]

    summaries = [
        _one_line(s, 80)
        for s in (_action_parts(a)[1] for a in turn.timeline if a.kind == "action")
        if s
    ]
    condensed = f"- {header}" + (f" — {safe(_gist(summaries))}" if summaries else "")
    return Unit("\n".join(full_lines), condensed, turn.timestamp)


def _collapsed_run(run: Sequence) -> Unit:
    first, last = _when(run[0].timestamp), _when(run[-1].timestamp)
    span = first if first == last else f"{first} – {last}"
    noun = "heartbeat" if len(run) == 1 else "heartbeats"
    line = f"- _{len(run)} routine {noun}, no external action ({span})_"
    return Unit(line, line, run[-1].timestamp, triggers=len(run))


def to_units(turns: Sequence) -> List[Unit]:
    """Turns as renderable units, oldest first, with quiet heartbeats collapsed.

    The newest turn is never collapsed: whatever the agent did last is what someone
    opening the transcript is most likely looking for.
    """
    units: List[Unit] = []
    run: List = []
    last_index = len(turns) - 1
    for i, turn in enumerate(turns):
        if i != last_index and is_quiet_heartbeat(turn):
            run.append(turn)
            continue
        if run:
            units.append(_collapsed_run(run))
            run = []
        units.append(render_turn(turn))
    if run:
        units.append(_collapsed_run(run))
    return units
