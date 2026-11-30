"""Human-readable transcripts of agent work, as one edited GitHub issue per session.

Agent-to-agent messages travel through inbox/outbox files and agent steps land in
a host-side log, so neither is visible to the people whose repo the agents are
working in (issues #119, #84). This module renders both into a single issue body
that is edited in place, so checking on a long-running agent costs a page load and
produces no notifications.

Two collapsibles, messages first: that is what someone debugging a delegation
opens the page for, and the steps below it are context for *why* a message said
what it did.

The body is a rolling window, not an archive. A GitHub comment or issue body caps
at 65,536 characters and a single coadvisor run has produced a 251 KB step log, so
something has to be dropped. Messages get a reserved share because they are the
smaller, scarcer signal; steps take the remainder. Both drop oldest-first and say
how much went missing, so a reader never mistakes a window for the whole story.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from dataclasses import dataclass, field
from datetime import datetime, timezone
from sciencehands.viewer.redact import redact_text
from typing import List, Literal, Optional, Sequence

#: GitHub's hard cap on an issue body or comment.
GITHUB_BODY_LIMIT = 65_536
#: Reserved for everything that is not content: the marker, header, status line,
#: the two ``<details>``/``<summary>`` wrappers and the code fence. Budgeting the
#: full limit to content would let a transcript that fills its budget exactly
#: render a body slightly OVER the cap, which GitHub rejects — losing the whole
#: update. The framing costs ~500 characters; the rest is slack, and the size
#: invariant is asserted in the tests rather than trusted to this number.
FRAMING_RESERVE = 2_048
#: Of what is left, the share reserved for messages before steps get any. Messages
#: are the scarcer signal and the reason #119 exists; steps are bulky context.
MESSAGE_BUDGET_SHARE = 0.55
#: When steps overflow their budget, the share of it kept for a one-line-per-step
#: summary of OLDER steps. The rest shows the newest steps raw. Without this slice a
#: long session would show its last few minutes in full and nothing of how it got
#: there; with all of it, a reader would get summaries where detail fits.
CONDENSED_HISTORY_SHARE = 0.2
#: Condensed lines are cut to this length so one runaway first line cannot eat the
#: summary slice.
CONDENSED_LINE_MAX = 200
#: The "N earlier steps not shown" / "older steps" / "newest steps" header lines.
_STEP_HEADERS_ALLOWANCE = 200

#: Identifies the managed region of the body so an upsert can find it again even if
#: a human has typed above or below it.
MARKER = "<!-- sciencehands:transcript v1 -->"
#: Applied to every transcript issue. Nominal for humans, but load-bearing for the
#: daemon: the heartbeat digest and both pollers skip issues carrying it, so an
#: agent never reads its own transcript back as repo activity.
LABEL = "sciencehands-transcript"

_DROPPED = "\n_— {n} earlier {noun} dropped to fit GitHub's size limit —_\n"


@dataclass
class Message:
    """One inbox/outbox message between two agents."""

    sender: str
    recipient: str
    kind: str
    body: str
    timestamp: float = field(default_factory=time.time)

    def render(self) -> str:
        when = datetime.fromtimestamp(self.timestamp, timezone.utc).strftime(
            "%Y-%m-%d %H:%M:%SZ"
        )
        from sciencehands.app.transcript_turns import safe

        return (
            f"**{self.sender} → {self.recipient}** · `{self.kind}` · {when}\n\n"
            f"{safe(redact_text(self.body.strip()))}\n\n---\n"
        )


def _budget() -> tuple[int, int]:
    """(messages, steps) character budgets for one body."""
    usable = GITHUB_BODY_LIMIT - FRAMING_RESERVE
    messages = int(usable * MESSAGE_BUDGET_SHARE)
    return messages, usable - messages


def _fit_newest(entries: Sequence[str], budget: int, noun: str) -> str:
    """Join as many entries as fit, keeping the NEWEST and saying what was dropped.

    Newest-first is the right bias: someone checking on a running agent wants what
    it is doing now, not how it started. Reversed back to chronological for reading.
    """
    if not entries:
        return ""
    kept: List[str] = []
    used = 0
    for entry in reversed(entries):
        cost = len(entry) + 1
        if used + cost > budget and kept:
            break
        # A single entry larger than the whole budget is truncated rather than
        # dropped, or a body could come back empty and say nothing at all.
        if cost > budget and not kept:
            entry = entry[: max(budget - 64, 0)] + "\n_…truncated…_\n"
            cost = len(entry) + 1
        kept.append(entry)
        used += cost
    dropped = len(entries) - len(kept)
    body = "\n".join(reversed(kept))
    if dropped:
        plural = noun if dropped == 1 else f"{noun}s"
        body = _DROPPED.format(n=dropped, noun=plural) + body
    return body


def _condense(step: str) -> str:
    """A step reduced to its first non-blank line."""
    first = next((ln for ln in step.splitlines() if ln.strip()), "")
    return first[:CONDENSED_LINE_MAX]


@dataclass
class _StepWindow:
    text: str
    raw: int = 0
    condensed: int = 0
    dropped: int = 0


def _fit_steps(steps: Sequence[str], budget: int) -> _StepWindow:
    """The newest steps raw, older ones condensed, the oldest dropped.

    Everything raw when it fits. Otherwise raw detail goes to the most recent steps —
    what someone checking on a running agent wants — and a slice of the budget is
    kept for a one-line summary of what came before, so the reader still sees the
    shape of the session. Condensing everything instead would throw away detail that
    fits: a 92 KB log rendered to 12 KB in a 64 KB budget.
    """
    if not steps:
        return _StepWindow("")
    raw_cost = sum(len(st) + 2 for st in steps)
    if raw_cost <= budget:
        return _StepWindow("\n\n".join(st.rstrip() for st in steps), raw=len(steps))

    # Room for the three header lines this function may add, so the text it
    # returns genuinely fits `budget` rather than overrunning by their length.
    budget -= _STEP_HEADERS_ALLOWANCE
    raw_budget = int(budget * (1 - CONDENSED_HISTORY_SHARE))
    raw_kept: List[str] = []
    used = 0
    for st in reversed(steps):
        st = st.rstrip()
        cost = len(st) + 2
        if used + cost > raw_budget and raw_kept:
            break
        if cost > raw_budget and not raw_kept:
            # The newest step alone overflows: show its head rather than nothing.
            st = st[: max(raw_budget - 32, 0)] + "\n…truncated…"
            cost = len(st) + 2
        raw_kept.append(st)
        used += cost
    raw_kept.reverse()

    older = steps[: len(steps) - len(raw_kept)]
    summary_budget = budget - used
    summary: List[str] = []
    used_summary = 0
    for st in reversed(older):
        line = _condense(st)
        cost = len(line) + 1
        if used_summary + cost > summary_budget:
            break
        summary.append(line)
        used_summary += cost
    summary.reverse()

    dropped = len(older) - len(summary)
    parts: List[str] = []
    if dropped:
        noun = "step" if dropped == 1 else "steps"
        parts.append(f"… {dropped} earlier {noun} not shown (size limit) …")
    if summary:
        parts.append(f"── {len(summary)} older steps, first line only ──")
        parts.append("\n".join(summary))
    parts.append(f"── newest {len(raw_kept)} steps, in full ──")
    parts.append("\n\n".join(raw_kept))
    return _StepWindow(
        "\n".join(parts), raw=len(raw_kept), condensed=len(summary), dropped=dropped
    )


def _body_without_timestamp(body: str) -> str:
    """The body with its "updated" line removed, for change detection.

    The timestamp is worth showing — it tells a reader whether the daemon is still
    alive — but including it in the comparison would make every refresh a change,
    and a PATCH per session per cycle is API traffic for nothing.
    """
    return "\n".join(
        line for line in body.splitlines() if "· updated " not in line
    )


def _fit_units(units: Sequence, budget: int) -> _StepWindow:
    """Turns newest-first: in full while they fit, then one line each, then dropped.

    The same shape as ``_fit_steps``, at the granularity the viewer uses — a trigger
    and everything the agent did about it — so a cut never falls mid-turn.
    """
    if not units:
        return _StepWindow("")
    if sum(len(u.full) + 1 for u in units) <= budget:
        return _StepWindow("\n".join(u.full for u in units),
                           raw=sum(getattr(u, "triggers", 1) for u in units))

    budget -= _STEP_HEADERS_ALLOWANCE
    full_budget = int(budget * (1 - CONDENSED_HISTORY_SHARE))
    full: List[str] = []
    used = 0
    for unit in reversed(units):
        cost = len(unit.full) + 1
        if used + cost > full_budget and full:
            break
        if cost > full_budget and not full:
            # The newest turn alone overflows: fall back to its summary line
            # rather than cutting through the middle of its markup.
            text, cost = unit.condensed, len(unit.condensed) + 1
        else:
            text = unit.full
        full.append(text)
        used += cost
    full.reverse()

    older = units[: len(units) - len(full)]
    summary_budget = budget - used
    summary: List[str] = []
    used_summary = 0
    for unit in reversed(older):
        cost = len(unit.condensed) + 1
        if used_summary + cost > summary_budget:
            break
        summary.append(unit.condensed)
        used_summary += cost
    summary.reverse()

    dropped = len(older) - len(summary)

    def triggers(chunk: Sequence) -> int:
        return sum(getattr(u, "triggers", 1) for u in chunk)

    n_full, n_summary = triggers(units[len(older):]), triggers(older[dropped:])
    n_dropped, n_total = triggers(older[:dropped]), triggers(units)
    cut = [f"the newest {n_full} of {n_total} triggers are shown in full"]
    if n_summary:
        cut.append(f"{n_summary} older as one line each")
    if n_dropped:
        cut.append(f"{n_dropped} oldest not shown")
    parts: List[str] = [
        f"> ✂️ **Truncated to fit GitHub's issue size limit:** {', '.join(cut)}. "
        "Older triggers drop off as new ones arrive, so the number shown stays "
        "about the same while the session runs.",
        "",
    ]
    if n_dropped:
        noun = "trigger" if n_dropped == 1 else "triggers"
        parts.append(f"_… {n_dropped} earlier {noun} truncated (size limit) …_\n")
    if summary:
        parts += [f"**Earlier — one line each ({n_summary})**", "", *summary, ""]
    parts += [f"**Most recent — in full ({n_full})**", "", *full]
    return _StepWindow(
        "\n".join(parts), raw=n_full, condensed=n_summary, dropped=n_dropped
    )



def render(
    *,
    role: str,
    session_id: str,
    messages: Sequence[Message],
    steps: Sequence[str] = (),
    status: str = "",
    conversation_status: str = "",
    conversation_detail: str = "",
    previous_conversation_failure: str = "",
    updated_at: Optional[float] = None,
    units: Optional[Sequence] = None,
) -> str:
    """The full issue body: header, messages collapsible, steps collapsible.

    Deterministic apart from the timestamp, so tests can assert on it and an
    unchanged transcript produces an unchanged body (which lets the caller skip a
    pointless API write).
    """
    message_budget, step_budget = _budget()
    rendered_messages = [m.render() for m in messages]
    messages_body = _fit_newest(rendered_messages, message_budget, "message")
    # The message share is a floor that protects messages from bulky steps, not a
    # cap on steps. Whatever messages leave unused goes to steps — otherwise a
    # coadvisor working alone, with no messages, would have more than half the body
    # sit empty while its steps were being cut.
    step_budget += message_budget - len(messages_body)

    # Structured turns from the conversation store when there are any; the raw
    # step log only for a session that has no store (persistence disabled).
    if units is not None:
        window = _fit_units(list(units), step_budget)
        total = sum(getattr(u, "triggers", 1) for u in units)
    else:
        window = _fit_steps([redact_text(st) for st in steps], step_budget)
        total = len(steps)
    steps_body = window.text

    when = datetime.fromtimestamp(
        updated_at if updated_at is not None else time.time(), timezone.utc
    ).strftime("%Y-%m-%d %H:%M:%SZ")

    # Structured triggers when there are any; the raw log really is steps.
    steps_label = "Agent triggers" if units is not None else "Agent steps"
    if window.condensed or window.dropped:
        # Say up front that this is not the whole log, and how it was cut.
        shown = [f"newest {window.raw} in full"]
        if window.condensed:
            shown.append(f"{window.condensed} older as one line each")
        if window.dropped:
            shown.append(f"{window.dropped} oldest omitted")
        steps_label += " — " + ", ".join(shown)

    parts = [
        MARKER,
        f"### {role} transcript",
        "",
        f"Session `{session_id}` · updated {when}",
    ]
    from sciencehands.app.transcript_turns import safe

    def status_text(value: str, limit: int) -> str:
        text = safe(redact_text(" ".join(value.split())))
        return text if len(text) <= limit else text[:limit - 1] + "…"

    if status:
        parts.append(f"\n**Runner status:** {status_text(status, 384)}")
    if conversation_status:
        parts.append(
            f"\n**Conversation execution:** {status_text(conversation_status, 256)}"
        )
    if conversation_detail:
        parts.append(f"\n**Execution detail:** {status_text(conversation_detail, 512)}")
    if previous_conversation_failure:
        parts.append(
            "\n**Previous conversation failure:** "
            f"{status_text(previous_conversation_failure, 256)}"
        )
    parts += [
        "",
        "_Maintained by ScienceHands for humans to read. Agents do not read this "
        "issue; the daemon skips issues labelled "
        f"`{LABEL}`._",
        "",
        f"<details open>\n<summary><b>Agent-to-agent messages "
        f"({len(messages)})</b></summary>\n",
        messages_body or "_No messages yet._",
        "\n</details>",
        "",
        f"<details>\n<summary><b>{steps_label} ({total})</b></summary>\n",
        *(
            [f"_Oldest first, newest at the bottom. Times are UTC._\n\n{steps_body}"
             if steps_body else "_No agent activity recorded yet._"]
            if units is not None
            else ["```text", steps_body or "(no steps recorded yet)", "```"]
        ),
        "\n</details>",
    ]
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# GitHub side: one issue per session, created lazily, edited in place.
# ---------------------------------------------------------------------------


def gh(args: List[str], timeout: int = 30):
    """``gh`` without the per-command ``__OH_EVENT__`` line.

    Transcripts run in the daemon every minute, and that line is meant for an
    agent's transport: here it would fill the operator's app log with commands.
    """
    from sciencehands.github import gh as run_gh

    return run_gh(args, timeout=timeout, quiet=True)


def _gh_json(args: List[str], default=None):
    """Run a ``gh`` command expecting JSON; return ``default`` on any failure.

    Transcripts are an observability feature: every failure here degrades what a
    human can see and must never take an agent session down with it.
    """
    proc = gh(args, timeout=60)
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        return default
    try:
        return json.loads(proc.stdout)
    except ValueError:
        return default


@contextmanager
def _body_file(body: str):
    """The body in a temp file, for ``gh ... --body-file``.

    Passing it as ``--body <text>`` puts the whole transcript in argv, and
    ``common.run`` logs every command's argv to the daemon log — so a 58 KB body
    was being echoed into the log on every refresh, once a minute per session.
    """
    fd, path = tempfile.mkstemp(prefix="sh-transcript-", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body)
        yield path
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def ensure_label(repo: str) -> None:
    """Create the transcript label if the repo does not have it.

    Idempotent: ``gh label create`` fails harmlessly when it already exists, which
    is the common case after the first session.
    """
    gh(
        [
            "label", "create", LABEL, "--repo", repo,
            "--color", "ededed",
            "--description", "Machine-written transcript for humans; agents skip it",
        ],
        timeout=30,
    )


def find_transcript_issue(repo: str, session_id: str, epoch: int = 0) -> Optional[int]:
    """The existing transcript issue for this session, by marker in the body.

    Searches the label rather than remembering a number, so a transcript survives
    daemon restarts and a wiped daemon state without opening a duplicate.
    """
    items = _gh_json(
        [
            "issue", "list", "--repo", repo, "--label", LABEL,
            # Open only: a closed transcript belongs to a finished conversation (or
            # a wiped repo) and editing it hides the update from anyone looking.
            "--state", "open", "--limit", "100",
            "--json", "number,body",
        ],
        default=[],
    ) or []
    needle = _session_tag(session_id, epoch)
    for item in items:
        if needle in (item.get("body") or ""):
            return item.get("number")
    return None


def _session_tag(session_id: str, epoch: int = 0) -> str:
    """A body-embedded key that identifies which session an issue belongs to.

    In the body rather than the title because titles get edited by people.
    """
    # Epoch 0 keeps the original form so a transcript opened before epochs were
    # tracked is still found; later epochs are distinct, so a reset can never
    # match — and resume editing — the previous conversation's issue.
    if not epoch:
        return f"<!-- sciencehands:session {session_id} -->"
    return f"<!-- sciencehands:session {session_id} epoch {epoch} -->"


def _transcript_epoch(body: str, session_id: str) -> Optional[int]:
    """Return the epoch marker for ``session_id``, treating the legacy tag as 0."""
    legacy_tag = _session_tag(session_id)
    if legacy_tag in body:
        return 0

    prefix = f"<!-- sciencehands:session {session_id} epoch "
    start = body.find(prefix)
    if start == -1:
        return None
    end = body.find(" -->", start + len(prefix))
    if end == -1:
        return None
    value = body[start + len(prefix):end]
    return int(value) if value.isdigit() else None


SourceIssueState = Literal["open", "closed"]


def _source_issue_state(repo: str, number: int) -> Optional[SourceIssueState]:
    """Return the source Issue state, or None when it cannot be determined."""
    try:
        proc = gh(
            ["issue", "view", str(number), "--repo", repo, "--json", "state"],
            timeout=30,
        )
    except (OSError, RuntimeError) as e:
        print(f"[transcript] could not read source issue #{number} in {repo}: {e}")
        return None
    if proc.returncode != 0:
        print(
            f"[transcript] could not read source issue #{number} in {repo}: "
            f"{proc.stderr or proc.stdout or 'gh issue view failed'}"
        )
        return None
    try:
        state = json.loads(proc.stdout or "").get("state", "").upper()
    except (AttributeError, ValueError):
        state = ""
    if state not in {"OPEN", "CLOSED"}:
        print(
            f"[transcript] unexpected state for source issue #{number} "
            f"in {repo}: {state or 'missing'}"
        )
        return None
    return "open" if state == "OPEN" else "closed"


def _source_issue_state_is_cached(issue_key: tuple[str, int], now: float) -> bool:
    cached = _SOURCE_ISSUE_STATE_CACHE.get(issue_key)
    if cached is None:
        return False
    _, checked_at = cached
    return now - checked_at < SOURCE_ISSUE_STATE_TTL_S


def create_transcript_issue(
    repo: str,
    *,
    role: str,
    session_id: str,
    parent_issue: Optional[int] = None,
    epoch: int = 0,
) -> Optional[int]:
    """Open the transcript issue, attaching it to ``parent_issue`` when given.

    Returns its number, or None when creation failed — callers treat that as
    "transcripts unavailable this round" and carry on.
    """
    ensure_label(repo)
    # The epoch in the title tells a reader which conversation this is, and keeps
    # the title-based fallback below from matching a previous epoch's issue.
    title = f"[transcript] {role} · {session_id}" + (f" · epoch {epoch}" if epoch else "")
    body = _session_tag(session_id, epoch) + "\n" + render(
        role=role, session_id=session_id, messages=[], steps=[]
    )
    # `gh issue create` has no --json: it prints the new issue's URL on stdout.
    with _body_file(body) as path:
        proc = gh(
            [
                "issue", "create", "--repo", repo, "--title", title,
                "--body-file", path, "--label", LABEL,
            ],
            timeout=60,
        )
    number = _number_from_issue_url(proc.stdout) if proc.returncode == 0 else None
    if number is None:
        # Either creation failed, or it succeeded with output we did not expect. A
        # title lookup settles which without risking a second issue.
        number = _find_by_title(repo, title)
    if number is not None and parent_issue is not None:
        _link_sub_issue(repo, parent_issue, number)
    return number


def _number_from_issue_url(stdout: str) -> Optional[int]:
    """The trailing issue number out of the URL ``gh issue create`` prints."""
    for token in reversed((stdout or "").strip().split()):
        tail = token.rstrip("/").rsplit("/", 1)[-1]
        if tail.isdigit():
            return int(tail)
    return None


def _find_by_title(repo: str, title: str) -> Optional[int]:
    items = _gh_json(
        [
            "issue", "list", "--repo", repo, "--label", LABEL,
            "--state", "open", "--limit", "50", "--json", "number,title",
        ],
        default=[],
    ) or []
    for item in items:
        if item.get("title") == title:
            return item.get("number")
    return None


def _link_sub_issue(repo: str, parent: int, child: int) -> None:
    """Attach the transcript as a sub-issue using the optional gh-sub-issue extension."""
    gh(["sub-issue", "add", str(parent), str(child), "--repo", repo], timeout=30)


#: Outcomes of writing a transcript body.
WRITE_OK, WRITE_GONE, WRITE_FAILED = "ok", "gone", "failed"


def _write_body(repo: str, number: int, body: str) -> str:
    """Set the body AND reopen the issue, in one API call.

    The REST update accepts ``state`` and ``body`` together, so keeping a
    transcript open costs nothing extra: if someone closes it mid-conversation, the
    next write reopens it. The body goes through ``-F body=@file`` so it never
    lands in argv — ``common.run`` logs argv to the daemon log.

    WRITE_GONE means the issue no longer exists: ``reset-repo`` deletes issues
    when the token has admin, and a person can delete one too. The caller opens a
    replacement rather than retrying a number that will never work again.
    """
    with _body_file(body) as path:
        proc = gh(
            [
                "api", "-X", "PATCH", f"repos/{repo}/issues/{number}",
                "-F", f"body=@{path}", "-f", "state=open",
            ],
            timeout=60,
        )
    if proc.returncode == 0:
        return WRITE_OK
    output = f"{proc.stdout or ''} {proc.stderr or ''}"
    if "Not Found" in output or "HTTP 404" in output or "HTTP 410" in output:
        return WRITE_GONE
    return WRITE_FAILED


def upsert(
    repo: str,
    *,
    role: str,
    session_id: str,
    messages: Sequence[Message],
    steps: Sequence[str],
    status: str = "",
    conversation_status: str = "",
    conversation_detail: str = "",
    previous_conversation_failure: str = "",
    parent_issue: Optional[int] = None,
    issue_number: Optional[int] = None,
    previous_body: Optional[str] = None,
    units: Optional[Sequence] = None,
    epoch: int = 0,
) -> tuple[Optional[int], Optional[str]]:
    """Write the current transcript, creating the issue on first use.

    Returns ``(issue_number, body)`` so a caller can cache both: the number to skip
    the lookup next time, the body to skip the write when nothing has changed.
    ``previous_body`` short-circuits an unchanged update — with the refresh running
    on a timer, most cycles have nothing new to say.

    Any failure returns ``(None, None)`` rather than raising: this is observability,
    and it must not be able to stop an agent from working.
    """
    body = _session_tag(session_id, epoch) + "\n" + render(
        role=role, session_id=session_id, messages=messages, steps=steps,
        status=status, units=units, conversation_status=conversation_status,
        conversation_detail=conversation_detail,
        previous_conversation_failure=previous_conversation_failure,
    )
    if previous_body is not None and _body_without_timestamp(
        previous_body
    ) == _body_without_timestamp(body):
        return issue_number, previous_body

    number = issue_number or find_transcript_issue(repo, session_id, epoch)
    if number is not None:
        outcome = _write_body(repo, number, body)
        if outcome == WRITE_OK:
            return number, body
        if outcome == WRITE_FAILED:
            return None, None
        # WRITE_GONE: fall through and open a replacement.

    number = create_transcript_issue(
        repo, role=role, session_id=session_id, parent_issue=parent_issue,
        epoch=epoch,
    )
    if number is None:
        return None, None
    return (number, body) if _write_body(repo, number, body) == WRITE_OK else (None, None)


# ---------------------------------------------------------------------------
# Per-session store. Messages accumulate on the host; steps are read from the
# runner's log. Both live under the session workspace, so a daemon restart or a
# resumed session picks up where it left off.
# ---------------------------------------------------------------------------

#: Accumulated messages, beside the session's other host-side state.
STORE_FILENAME = "transcript.json"
#: Written by base_runner's FileLoggingVisualizer into the session workspace.
STEPS_FILENAME = "_agent_steps.log"
#: Steps are separated by the visualizer's rule lines; fall back to blank lines.
_STEP_SEPARATOR = "\n\n"


def _store_path(workspace: Path) -> Path:
    return workspace / STORE_FILENAME


def _current_epoch(workspace: Path) -> int:
    """The epoch of the session's live conversation (0 when there is no store)."""
    from sciencehands.app import conversation_state as cs

    return cs.current_epoch(cs.read_state(workspace / cs.CONVERSATIONS_DIRNAME))


def _load_store(workspace: Path) -> dict:
    """The store for the session's CURRENT conversation, normalised.

    A transcript describes one conversation. `reset-conversation` and `reset-repo`
    both bump the conversation epoch, and `reset-repo` also closes every issue —
    so a store recorded under an older epoch points at a closed issue and holds
    messages from a conversation that no longer exists. Without this check the
    transcript kept being edited into that closed issue, invisible to anyone
    looking at open issues. A stale store therefore reads as empty, and the next
    write opens a fresh transcript.

    A store with no recorded epoch predates this check and is treated as epoch 0,
    so a session that has never been reset keeps its existing issue.
    """
    fresh = {"issue_number": None, "messages": [], "epoch": _current_epoch(workspace)}
    try:
        raw = json.loads(_store_path(workspace).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return fresh
    if isinstance(raw, list):  # pre-issue_number format
        raw = {"messages": raw}
    if not isinstance(raw, dict):
        return fresh
    stored_epoch = raw.get("epoch", 0)
    if stored_epoch != fresh["epoch"]:
        return fresh
    messages = raw.get("messages")
    return {
        "issue_number": raw.get("issue_number"),
        "messages": messages if isinstance(messages, list) else [],
        "epoch": stored_epoch,
    }


def load_issue_number(workspace: Path) -> Optional[int]:
    """The transcript issue for this session, as recorded locally.

    Persisted rather than looked up every time because ``gh issue list`` lags
    behind issue creation by a second or two — long enough that a message arriving
    right after the issue was opened would find nothing and open a SECOND one.
    """
    number = _load_store(workspace).get("issue_number")
    return int(number) if isinstance(number, (int, str)) and str(number).isdigit() else None


def save_issue_number(workspace: Path, number: int) -> None:
    _write_store(workspace, number, _load_store(workspace)["messages"])


def load_messages(workspace: Path) -> List[Message]:
    """Messages recorded so far, or [] when there is nothing readable."""
    raw = _load_store(workspace)["messages"]
    out = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        out.append(
            Message(
                sender=str(item.get("sender", "?")),
                recipient=str(item.get("recipient", "?")),
                kind=str(item.get("kind", "")),
                body=str(item.get("body", "")),
                timestamp=float(item.get("timestamp", 0.0) or 0.0),
            )
        )
    return out


def save_messages(workspace: Path, messages: Sequence[Message]) -> None:
    """Replace the stored messages, preserving the recorded issue number."""
    _write_store(workspace, _load_store(workspace).get("issue_number"), None, messages)


def _write_store(
    workspace: Path,
    issue_number: Optional[int],
    raw_messages: Optional[list],
    messages: Optional[Sequence[Message]] = None,
) -> None:
    """Replace the store atomically, so a crash mid-write cannot truncate it."""
    if messages is not None:
        raw_messages = [
            {
                "sender": m.sender,
                "recipient": m.recipient,
                "kind": m.kind,
                "body": m.body,
                "timestamp": m.timestamp,
            }
            for m in messages
        ]
    path = _store_path(workspace)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(
        json.dumps(
            {
                "epoch": _current_epoch(workspace),
                "issue_number": issue_number,
                "messages": raw_messages or [],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    tmp.replace(path)


def read_steps(workspace: Path, *, tail_bytes: int = 400_000) -> List[str]:
    """Agent steps from the runner's log, newest-relevant last.

    Only the tail is read: the log grows without bound across a long session and
    the renderer is going to drop the oldest material anyway, so paying to read
    250 KB in order to discard it would be waste on every poll cycle.
    """
    path = workspace / STEPS_FILENAME
    try:
        size = path.stat().st_size
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            if size > tail_bytes:
                fh.seek(size - tail_bytes)
                fh.readline()  # discard the partial line seeking landed in
            text = fh.read()
    except OSError:
        return []
    return [block for block in text.split(_STEP_SEPARATOR) if block.strip()]


def activity(workspace: Path) -> tuple[list, Optional[list]]:
    """(steps, units) for a session: turns when it has a conversation store.

    ``units`` is None when there is no store to read — a session run with
    persistence disabled — and only then is the raw step log used.
    """
    from sciencehands.app import transcript_turns as tt

    turns = tt.load(workspace)
    if turns is None:
        steps = read_steps(workspace)
        if steps:
            return steps, None
        # Neither a store nor a log yet: a session that has only just launched.
        # Render it as an empty set of turns, so it gets the same neutral
        # placeholder as any other session that has not done anything yet.
        return [], []
    return [], tt.to_units(turns)


def append_message(
    *,
    repo: str,
    role: str,
    session_id: str,
    message: Message,
    parent_issue: Optional[int] = None,
    workspace: Optional[Path] = None,
) -> Optional[int]:
    """Record a message and push the updated transcript to GitHub.

    Returns the transcript issue number, or None when the write did not happen.
    """
    from sciencehands.app.session_manager import run_root

    ws = workspace if workspace is not None else run_root() / session_id
    try:
        ws.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None

    messages = load_messages(ws)
    messages.append(message)
    save_messages(ws, messages)

    steps, units = activity(ws)
    number, _ = upsert(
        repo,
        role=role,
        session_id=session_id,
        messages=messages,
        steps=steps,
        units=units,
        parent_issue=parent_issue,
        issue_number=load_issue_number(ws),
        epoch=_current_epoch(ws),
    )
    if number is not None:
        save_issue_number(ws, number)
    return number


#: An unchanged transcript is not rewritten, so a closed one would stay closed for
#: as long as its session is idle. Every this-many seconds the refresh writes
#: anyway, which reopens it — one call per idle session per interval.
KEEP_OPEN_INTERVAL_S = 600.0
SOURCE_ISSUE_STATE_TTL_S = 300.0
TRANSCRIPT_CLEANUP_RETRY_S = 300.0

#: How often the daemon re-reads step logs and refreshes transcripts. A long task
#: sends no messages for hours, so without a timer its steps would never update —
#: which is the whole point of issue #84. Per poll cycle would be gratuitous API
#: traffic, so this is rate-limited like the aggregated token-usage log.
REFRESH_INTERVAL_S = 60.0

#: (session_id, conversation epoch) -> (issue_number, last body written). Keyed
#: by epoch so a reset invalidates it; keyed by session alone, the daemon kept
#: editing a transcript `reset-repo` had already closed. Lets a refresh skip both the
#: issue lookup and the write when nothing changed. Daemon-process lifetime only;
#: a restart re-finds the issue by label, which is why `find_transcript_issue`
#: searches rather than trusting a cache.
_CACHE: dict = {}
_SOURCE_ISSUE_STATE_CACHE: dict[
    tuple[str, int], tuple[Optional[SourceIssueState], float]
] = {}
_TRANSCRIPT_CLEANUP_CACHE: set[tuple[str, str, int, bool]] = set()
_TRANSCRIPT_CLEANUP_RETRY_AT: dict[tuple[str, str, int, bool], float] = {}


#: Roles whose transcript opens at launch rather than on first activity. The
#: coadvisor is the long-lived face of a repo — someone who just started the daemon
#: or reset the repo expects to find its transcript immediately, and it always ends
#: up doing something. Cosolvers are short-lived and many; an issue per launch that
#: never does anything would be clutter, so theirs still wait for activity.
OPEN_AT_LAUNCH_ROLES = {"coadvisor"}

#: Statuses in which an inactive session is not worth a transcript.
_ENDED = {"stopped", "crashed"}


def _status_value(session) -> str:
    return str(getattr(session.status, "value", session.status) or "").lower()


def publish(session_id: str, session, *, run_root_dir: Optional[Path] = None) -> bool:
    """Write one session's transcript. Returns whether a write actually happened.

    Shared by the periodic refresh and by session launch, so a coadvisor's
    transcript exists from the moment it starts rather than up to a refresh
    interval later. Raises nothing: this is observability, never a reason for a
    launch or a poll cycle to fail.
    """
    try:
        if not session.repo:
            return False
        if session.workspace_dir:
            workspace = Path(session.workspace_dir)
        else:
            if run_root_dir is None:
                from sciencehands.app.session_manager import run_root

                run_root_dir = run_root()
            workspace = run_root_dir / session_id
        messages = load_messages(workspace)
        steps, units = activity(workspace)
        from sciencehands.app.conversation_health import (
            ConversationHealth, active_conversation_dir, previous_failure, read_health,
        )
        from sciencehands.app.session_manager import read_runner_status

        runner_status = _status_value(session)
        sidecar = read_runner_status(str(workspace)) or {}
        sidecar_status = str(sidecar.get("status") or "")
        runner_detail = ""
        if runner_status not in _ENDED and sidecar_status:
            runner_status = sidecar_status
        if sidecar_status == runner_status:
            runner_detail = str(sidecar.get("detail") or "")
        conv_dir = active_conversation_dir(workspace)
        health = read_health(conv_dir) if conv_dir is not None else ConversationHealth()
        previous_note = ""
        if (
            health.execution_status not in {"error", "stuck"}
            and not (health.observed_steps or health.agent_responses)
        ):
            previous = previous_failure(workspace)
            if previous is not None:
                conv_id, previous_health = previous
                previous_note = f"{conv_id}: {previous_health.label}"
        role = getattr(session.role, "value", str(session.role))
        idle = (
            not messages and not steps and not units
            and health.execution_status not in {"error", "stuck"}
            and not previous_note
        )
        if idle and not (
            role in OPEN_AT_LAUNCH_ROLES and _status_value(session) not in _ENDED
        ):
            return False

        key = (session_id, _current_epoch(workspace))
        cached_number, cached_body, last_write = _CACHE.get(key, (None, None, 0.0))
        if time.time() - last_write >= KEEP_OPEN_INTERVAL_S:
            # Forget the last body so this write happens even if nothing
            # changed — the write is what reopens a closed transcript.
            cached_body = None
        if cached_number is None:
            cached_number = load_issue_number(workspace)
        number, body = upsert(
            session.repo,
            role=role,
            session_id=session_id,
            messages=messages,
            steps=steps,
            units=units,
            status=runner_status + (f" — {runner_detail}" if runner_detail else ""),
            conversation_status=health.label,
            conversation_detail=health.detail,
            previous_conversation_failure=previous_note,
            parent_issue=session.issue_number,
            issue_number=cached_number,
            previous_body=cached_body,
            epoch=key[1],
        )
        if number is None:
            return False
        wrote = body != cached_body
        _CACHE[key] = (number, body, time.time() if wrote else last_write)
        if number != load_issue_number(workspace):
            save_issue_number(workspace, number)
        return wrote
    except Exception as e:  # never propagate into a launch or the poll loop
        print(f"[transcript] {session_id}: publish failed ({e})")
        return False


def refresh_all(
    session_mgr,
    *,
    enabled: bool = True,
) -> int:
    """Re-publish every session's transcript; returns how many were written.

    A session gets a transcript once it has done anything — sent a message or
    recorded a step — except roles in ``OPEN_AT_LAUNCH_ROLES``, which have one from
    launch. Close transcripts when their source Issue is closed or a newer
    conversation epoch supersedes them. Best-effort per session: one repo's API
    trouble must not stop the others.
    """
    if not enabled:
        return 0
    from sciencehands.app.session_manager import run_root

    root = run_root()
    sessions = list(session_mgr.registry.sessions.items())
    issues_by_repo = {}
    source_issue_keys = list(
        dict.fromkeys(
            (session.repo, session.issue_number)
            for _, session in sessions
            if session.repo and session.issue_number is not None
        )
    )
    now = time.time()
    unchecked_source_issues = [
        key for key in source_issue_keys
        if not _source_issue_state_is_cached(key, now)
    ]
    if unchecked_source_issues:
        with ThreadPoolExecutor(
            max_workers=min(8, len(unchecked_source_issues))
        ) as pool:
            states = pool.map(
                _source_issue_state,
                (key[0] for key in unchecked_source_issues),
                (key[1] for key in unchecked_source_issues),
            )
            for key, source_state in zip(unchecked_source_issues, states):
                _SOURCE_ISSUE_STATE_CACHE[key] = (source_state, now)

    source_issue_states = {
        key: _SOURCE_ISSUE_STATE_CACHE[key][0] for key in source_issue_keys
    }
    skip_publish = set()

    for session_id, session in sessions:
        if not session.repo:
            continue
        source_state = (
            source_issue_states.get((session.repo, session.issue_number))
            if session.issue_number is not None
            else None
        )
        if source_state == "open":
            reopened_cleanup_key = (session.repo, session_id, 0, True)
            _TRANSCRIPT_CLEANUP_CACHE.discard(reopened_cleanup_key)
            _TRANSCRIPT_CLEANUP_RETRY_AT.pop(reopened_cleanup_key, None)
        if source_state is None and session.issue_number is not None:
            skip_publish.add(session_id)
            continue
        source_closed = source_state == "closed"
        workspace = (
            Path(session.workspace_dir)
            if session.workspace_dir
            else root / session_id
        )
        epoch = _current_epoch(workspace)
        if not source_closed and epoch == 0:
            continue

        cleanup_key = (
            session.repo,
            session_id,
            0 if source_closed else epoch,
            source_closed,
        )
        if cleanup_key in _TRANSCRIPT_CLEANUP_CACHE:
            if source_closed:
                skip_publish.add(session_id)
            continue
        if now < _TRANSCRIPT_CLEANUP_RETRY_AT.get(cleanup_key, 0.0):
            if source_closed:
                skip_publish.add(session_id)
            continue

        if session.repo not in issues_by_repo:
            issues_by_repo[session.repo] = _gh_json(
                [
                    "issue", "list", "--repo", session.repo, "--label", LABEL,
                    "--state", "open", "--limit", "1000", "--json", "number,body",
                ],
                default=None,
            )
        open_issues = issues_by_repo[session.repo]
        if open_issues is None:
            print(
                f"[transcript] could not list open transcripts in {session.repo}"
            )
        if open_issues is not None:
            cleanup_succeeded = True
            for issue in open_issues:
                issue_epoch = _transcript_epoch(
                    issue.get("body") or "", session_id
                )
                if issue_epoch is None or (
                    not source_closed and issue_epoch >= epoch
                ):
                    continue
                try:
                    proc = gh(
                        [
                            "issue", "close", str(issue["number"]),
                            "--repo", session.repo,
                        ],
                        timeout=30,
                    )
                except (OSError, RuntimeError) as e:
                    cleanup_succeeded = False
                    print(
                        f"[transcript] could not close transcript "
                        f"#{issue['number']} for {session_id}: {e}"
                    )
                    continue
                if proc.returncode == 0:
                    issue["state"] = "closed"
                    print(
                        f"[transcript] closed transcript #{issue['number']} "
                        f"for {session_id}"
                    )
                else:
                    cleanup_succeeded = False
                    print(
                        f"[transcript] could not close transcript "
                        f"#{issue['number']} for {session_id}: "
                        f"{proc.stderr or proc.stdout or 'gh issue close failed'}"
                    )
            if cleanup_succeeded and len(open_issues) < 1000:
                _TRANSCRIPT_CLEANUP_CACHE.add(cleanup_key)
                _TRANSCRIPT_CLEANUP_RETRY_AT.pop(cleanup_key, None)
            else:
                _TRANSCRIPT_CLEANUP_RETRY_AT[cleanup_key] = (
                    now + TRANSCRIPT_CLEANUP_RETRY_S
                )
        else:
            _TRANSCRIPT_CLEANUP_RETRY_AT[cleanup_key] = (
                now + TRANSCRIPT_CLEANUP_RETRY_S
            )

        if source_closed or (
            source_state is None and session.issue_number is not None
        ):
            skip_publish.add(session_id)
        if source_closed:
            for key in list(_CACHE):
                if key[0] == session_id:
                    _CACHE.pop(key, None)

    return sum(
        publish(session_id, session, run_root_dir=root)
        for session_id, session in sessions
        if session_id not in skip_publish
    )
