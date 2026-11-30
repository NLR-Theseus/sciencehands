"""Localhost-only HTML viewer for agent trigger prompts.

Run with ``python -m sciencehands.viewer``; the run root is re-scanned on every
request, so a live daemon's new turns show up on refresh.
"""

from __future__ import annotations

import difflib
import hashlib
import html
import json
import os
from collections import Counter
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, quote, unquote, urlencode, urlparse

from sciencehands import paths
from sciencehands.viewer.event_reader import (
    DEFAULT_RUN_ROOT,
    Activity,
    SessionSummary,
    discover_archive_sessions,
    discover_sessions,
    load_llm_inputs,
    load_session_detail,
)

CSS = """
:root { color-scheme: light dark; }
body { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; margin: 1.5rem;
       line-height: 1.4; }
h1, h2, h3 { font-family: system-ui, sans-serif; }
h1 { overflow-wrap: anywhere; }
a { color: #2563eb; }
.table-scroll { max-width: 100%; overflow-x: auto; }
table { border-collapse: collapse; width: 100%; font-size: 0.85rem; }
th, td { border-bottom: 1px solid #8884; padding: 0.35rem 0.5rem; text-align: left; }
th { font-family: system-ui, sans-serif; }
pre { white-space: pre-wrap; word-break: break-word; background: #8881;
      padding: 0.75rem; border-radius: 6px; font-size: 0.8rem; max-height: 42rem;
      overflow: auto; }
details { border: 1px solid #8884; border-radius: 6px; padding: 0.5rem 0.75rem;
          margin: 0.5rem 0; }
summary { cursor: pointer; font-family: system-ui, sans-serif; }
.badge { display: inline-block; background: #8882; border-radius: 4px;
         padding: 0.1rem 0.4rem; margin-right: 0.35rem; font-size: 0.75rem; }
.kind-initial_trigger { background: #2563eb33; }
.kind-followup { background: #16a34a33; }
.kind-other { background: #f59e0b33; }
.muted { color: #8888; }
form { font-family: system-ui, sans-serif; margin: 0.75rem 0; }
.llm-capture { border-left: 3px solid #2563eb66; padding-left: 0.75rem; }
.llm-capture h4 { font-family: system-ui, sans-serif; margin-bottom: 0.35rem; }
.llm-capture dl { margin: 0.5rem 0 0.5rem 1rem; }
.llm-capture dt { font-weight: bold; overflow-wrap: anywhere; }
.llm-capture dd { margin-left: 1rem; }
.llm-capture summary { overflow-wrap: anywhere; }
"""

REFRESH_JS = """
(() => {
    // Patch the DOM in place (no reload) so open <details>, scroll, and inputs survive.
    function morph(oldNode, newNode) {
        if (oldNode.nodeType !== newNode.nodeType || oldNode.nodeName !== newNode.nodeName) {
            oldNode.replaceWith(newNode);
            return;
        }
        if (oldNode.nodeType !== Node.ELEMENT_NODE) {
            if (oldNode.nodeValue !== newNode.nodeValue) oldNode.nodeValue = newNode.nodeValue;
            return;
        }
        if (oldNode.dataset.loaded === 'true'
            && oldNode.dataset.llmInputs === newNode.dataset.llmInputs) return;
        if (oldNode.isEqualNode(newNode)) return;
        for (const {name} of [...oldNode.attributes]) {
            if (name !== 'open' && !newNode.hasAttribute(name)) oldNode.removeAttribute(name);
        }
        for (const {name, value} of [...newNode.attributes]) {
            if (name !== 'open' && oldNode.getAttribute(name) !== value) oldNode.setAttribute(name, value);
        }
        const oldKids = [...oldNode.childNodes];
        const newKids = [...newNode.childNodes];
        newKids.forEach((kid, i) => {
            if (i < oldKids.length) morph(oldKids[i], kid);
            else oldNode.appendChild(kid);
        });
        oldKids.slice(newKids.length).forEach((kid) => kid.remove());
    }
    async function patch() {
        const response = await fetch(location.href, {cache: 'no-store'});
        if (!response.ok) return;
        const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
        const openIds = new Set(
            [...document.querySelectorAll('details[id]')].filter((d) => d.open).map((d) => d.id));
        const x = scrollX, y = scrollY;
        document.title = doc.title;
        morph(document.body, doc.body);
        document.querySelectorAll('details[id]').forEach((d) => { d.open = openIds.has(d.id); });
        scrollTo(x, y);
    }
    let revision = null;
    async function check() {
        if (document.hidden) return;
        try {
            const response = await fetch('/api/revision', {cache: 'no-store'});
            if (!response.ok) return;
            const next = await response.text();
            if (revision !== null && revision !== next) await patch();
            revision = next;
        } catch (_) { /* The server may be shutting down. */ }
    }
    check();
    setInterval(check, 3000);
    document.addEventListener('visibilitychange', check);
    document.addEventListener('toggle', async (event) => {
        const disclosure = event.target;
        if (!(disclosure instanceof HTMLDetailsElement) || !disclosure.open
            || !disclosure.dataset.llmInputs || disclosure.dataset.loaded) return;
        const output = disclosure.querySelector('[data-llm-content]');
        disclosure.dataset.loaded = 'loading';
        output.textContent = 'Loading captured SDK log...';
        try {
            const response = await fetch(disclosure.dataset.llmInputs, {cache: 'no-store'});
            if (!response.ok) {
                const data = await response.json();
                throw new Error(data.error || `HTTP ${response.status}`);
            }
            output.innerHTML = await response.text();
            disclosure.dataset.loaded = 'true';
        } catch (error) {
            output.textContent = `${error.message} Close and reopen to retry.`;
            delete disclosure.dataset.loaded;
        }
    }, true);
})();
"""


def _page(title: str, body: str) -> bytes:
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        f"<title>{html.escape(title)}</title><style>{CSS}</style>"
        "<script src='/refresh.js' defer></script></head><body>"
        f"{body}</body></html>"
    ).encode()


def _ts(epoch: float) -> str:
    if not epoch:
        return "-"
    return datetime.fromtimestamp(epoch).strftime("%Y-%m-%d %H:%M:%S")


def _trigger_kind(turn) -> str:
    """Trigger kind (discussion_comment, team_heartbeat, ...), not the turn's position."""
    return turn.trigger.get("kind") or turn.kind


def _badges(pairs: list[tuple[str, object]]) -> str:
    return "".join(
        f"<span class='badge'>{html.escape(k)}: {html.escape(str(v))}</span>"
        for k, v in pairs
        if v not in (None, "", 0)
    )


def _capture_pre(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, indent=2, ensure_ascii=False)
    return f"<pre>{html.escape(text)}</pre>"


def _capture_section(title: str, body: str, *, opened: bool = False) -> str:
    return (
        f"<details{' open' if opened else ''}><summary>{html.escape(title)}</summary>"
        f"{body}</details>"
    )


def _capture_value(value: Any) -> str:
    """Unescape embedded JSON for display without changing the raw capture."""
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError:
            return _capture_pre(value)
        if isinstance(decoded, (dict, list)):
            return _capture_value(decoded)
    if isinstance(value, dict):
        return "<dl>" + "".join(
            f"<dt>{html.escape(key)}</dt><dd>{_capture_value(item)}</dd>"
            for key, item in value.items()
        ) + "</dl>"
    if isinstance(value, list):
        return "".join(
            _capture_section(f"Item {i + 1}", _capture_value(item))
            for i, item in enumerate(value)
        ) or _capture_pre(value)
    return _capture_pre(value)


def _capture_item(item: Any, index: int, *, opened: bool = False) -> str:
    if not isinstance(item, dict):
        return _capture_section(f"{index + 1}. Input item", _capture_value(item), opened=opened)
    kind = item.get("type") or "message"
    role = item.get("role") or ("tool" if kind == "function_call_output" else "assistant")
    title = f"{index + 1}. {role} / {kind}"
    if item.get("name"):
        title += f" / {item['name']}"
    content = item.get("content")
    if isinstance(content, str):
        preview = content
    elif isinstance(content, list):
        preview = " ".join(
            part["text"] for part in content
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        )
    else:
        preview = ""
    if preview:
        title += " - " + " ".join(preview.split())[:100]
    body = ""
    for key, value in item.items():
        if key in ("role", "type", "name"):
            continue
        if key == "content" and isinstance(value, list):
            for part in value:
                if isinstance(part, dict) and part.get("type") in (
                    "text", "input_text", "output_text",
                ) and isinstance(part.get("text"), str):
                    body += _capture_pre(part["text"])
                    extra = {k: v for k, v in part.items() if k not in ("type", "text")}
                    if extra:
                        body += _capture_section("Content metadata", _capture_value(extra))
                else:
                    body += _capture_value(part)
        else:
            body += f"<h4>{html.escape(key)}</h4>{_capture_value(value)}"
    return _capture_section(title, body, opened=opened)


def _render_llm_capture(inputs: dict[str, Any]) -> str:
    log = inputs["log"]
    response = log.get("response")
    response = response if isinstance(response, dict) else {}
    body = _badges([
        ("model", inputs.get("model")),
        ("usage", inputs.get("usage_id")),
        ("API", log.get("llm_path", "chat")),
        ("context window", log.get("context_window")),
        ("cost", f"${log['cost']:.6f}" if isinstance(log.get("cost"), (int, float)) else None),
        ("latency (s)", round(log["latency_sec"], 2)
         if isinstance(log.get("latency_sec"), (int, float)) else None),
    ])
    if "usage_summary" in log:
        body += _capture_section("Token usage", _capture_value(log["usage_summary"]))
    if "instructions" in log:
        body += _capture_section("System instructions", _capture_pre(log["instructions"]))
    history = log.get("input") if isinstance(log.get("input"), list) else log.get("messages", [])
    body += _capture_section(
        f"Conversation history ({len(history)} items, submitted order)",
        "".join(_capture_item(item, i, opened=i == len(history) - 1)
                for i, item in enumerate(history)),
        opened=True,
    )
    tools = log.get("tools")
    if isinstance(tools, list):
        body += _capture_section(
            f"Tool definitions ({len(tools)})",
            "".join(
                _capture_section(
                    str(tool.get("name") or tool.get("title") or tool.get("kind") or f"Tool {i + 1}"),
                    _capture_value(tool),
                ) if isinstance(tool, dict) else _capture_value(tool)
                for i, tool in enumerate(tools)
            ),
        )
    if "kwargs" in log:
        body += _capture_section("Request settings", _capture_value(log["kwargs"]))
    if response:
        output = response.get("output")
        if not isinstance(output, list):
            choices = response.get("choices", [])
            output = [
                choice.get("message", choice) if isinstance(choice, dict) else choice
                for choice in choices
            ] if isinstance(choices, list) else []
        body += _capture_section(
            "Response output",
            "".join(_capture_item(item, i, opened=True) for i, item in enumerate(output))
            or _capture_pre(response),
            opened=True,
        )
    if "error" in log:
        body += _capture_section("Request error", _capture_value(log["error"]), opened=True)
    body += _capture_section("Raw SDK capture (redacted JSON)", _capture_pre(inputs))
    return f"<div class='llm-capture'>{body}</div>"


def _render_index(
    sessions: list[SessionSummary], role_filter: str, repo_filter: str
) -> bytes:
    rows = []
    for s in sessions:
        sid = html.escape(s.session_id)
        rows.append(
            "<tr>"
            f"<td><a href='/session/{quote(s.session_id)}'>{sid}</a></td>"
            f"<td>{html.escape(s.task or '-')}</td>"
            f"<td>{html.escape(s.role)}</td>"
            f"<td>{html.escape(s.repo)}</td>"
            f"<td>{html.escape(str(s.issue_number)) if s.issue_number else '-'}</td>"
            f"<td>{html.escape(s.identity or '-')}</td>"
            f"<td>{html.escape(s.model)}</td>"
            f"<td>{s.turn_count}</td>"
            f"<td>{html.escape(s.status or '-')}</td>"
            f"<td>{html.escape(s.status_detail or '-')}</td>"
            f"<td>{html.escape(s.execution_label)}</td>"
            f"<td>{html.escape(s.execution_detail or '-')}</td>"
            f"<td>{html.escape(s.previous_conversation_failure or '-')}</td>"
            f"<td>{html.escape(s.conversation_note or '-')}</td>"
            f"<td>${s.cost:.4f}</td>"
            f"<td class='muted'>{_ts(s.last_activity)}</td>"
            "</tr>"
        )
    body = (
        "<h1>ScienceHands Agent Team Viewer</h1>"
        "<form method='get' action='/'>"
        f"role <input name='role' value='{html.escape(role_filter)}'> "
        f"repo <input name='repo' value='{html.escape(repo_filter)}'> "
        "<button type='submit'>filter</button></form>"
        "<form method='get' action='/search'>"
        "search prompts <input name='q'> <button type='submit'>go</button></form>"
        "<div class='table-scroll'><table><tr><th>session</th><th>task</th><th>role</th><th>repo</th><th>issue</th>"
        "<th>identity</th><th>model</th><th>triggers</th><th>runner status</th>"
        "<th>runner detail</th><th>execution status</th><th>execution detail</th>"
        "<th>previous conversation failure</th>"
        "<th>conversation</th><th>cost</th>"
        "<th>last activity</th></tr>" + "".join(rows) + "</table></div>"
    )
    if not rows:
        body += "<p class='muted'>No sessions with a persisted conversation found.</p>"
    return _page("ScienceHands Agent Team Viewer", body)


def _render_llm_disclosure(session_id: str, entry: Activity, disclosure_id: str) -> str:
    if entry.llm_log_id:
        params = {"log_id": entry.llm_log_id}
    elif entry.llm_response_id:
        params = {"response_id": entry.llm_response_id}
    elif entry.kind in ("action", "message", "llm_request"):
        return "<p class='muted'>LLM inputs unavailable: no capture correlation ID.</p>"
    else:
        return ""
    params["format"] = "html"
    url = f"/api/session/{quote(session_id, safe='')}/llm-inputs?{urlencode(params)}"
    return (
        f"<details id='{disclosure_id}' data-llm-inputs='{html.escape(url)}'>"
        "<summary>LLM inputs (captured SDK log, redacted)</summary>"
        "<p>Includes the full message history submitted to the SDK, after condensation, "
        "plus tool definitions and request settings. Not a provider wire capture; "
        "SDK retries and proxy transformations may differ.</p>"
        "<div data-llm-content>Expand to load the captured SDK log.</div></details>"
    )


def _render_session(detail, kind_filter: str = "") -> bytes:
    s = detail.summary
    header = (
        f"<h1>{html.escape(s.session_id)}</h1>"
        "<p><a href='/'>&larr; all sessions</a></p>"
        + _badges(
            [
                ("role", s.role),
                ("task", s.task),
                ("repo", s.repo),
                ("issue", s.issue_number),
                ("identity", s.identity),
                ("identity_class", s.identity_class),
                ("model", s.model),
                ("runner status", s.status),
                ("runner detail", s.status_detail),
                ("execution status", s.execution_label),
                ("execution detail", s.execution_detail),
                ("previous conversation failure", s.previous_conversation_failure),
                ("conversation", s.conversation_note),
                ("cost", f"${s.cost:.4f}"),
                ("triggers", s.turn_count),
            ]
        )
    )
    header += (
        "<details><summary>System prompt "
        f"({len(detail.system_prompt)} chars)</summary>"
        f"<pre>{html.escape(detail.system_prompt)}</pre></details>"
        "<details><summary>Agent config (meta.json, redacted)</summary>"
        f"<pre>{html.escape(json.dumps(detail.agent_config, indent=2))}</pre></details>"
    )

    turns = detail.turns
    if len(turns) > 1:
        options = "".join(
            f"<option value='{t.index}'>#{t.index} {html.escape(_trigger_kind(t))}</option>"
            for t in turns
        )
        header += (
            f"<form method='get' action='/session/{quote(s.session_id)}/diff'>"
            f"diff prompt <select name='i'>{options}</select> vs "
            f"<select name='j'>{options}</select> "
            "<button type='submit'>compare</button></form>"
        )

    counts = Counter(_trigger_kind(t) for t in turns)
    links = " ".join(
        f"<a href='/session/{quote(s.session_id)}?kind={quote(k)}'>"
        f"{html.escape(k)} ({n})</a>"
        for k, n in sorted(counts.items())
    )
    header += (
        f"<p>Trigger kinds: {links} "
        f"<a href='/session/{quote(s.session_id)}'>all ({len(turns)})</a></p>"
    )
    if kind_filter:
        turns = [t for t in turns if _trigger_kind(t) == kind_filter]

    blocks = []
    for t in turns:
        trigger_badges = _badges(sorted(t.trigger.items()))
        stats = _badges(
            [
                ("chars", t.char_count),
                ("~tokens", t.approx_tokens),
                ("actions", t.action_count),
                ("observations", t.observation_count),
                ("sections", ", ".join(t.sections)),
            ]
        )
        timeline = "".join(
            f"<details id='turn{t.index}-event{n}'><summary>"
            f"{html.escape('LLM request' if entry.kind == 'llm_request' else entry.kind.title())}: "
            f"{html.escape(entry.label)} "
            f"<span class='muted'>{html.escape(entry.timestamp)}</span></summary>"
            f"<pre>{html.escape(entry.content)}</pre>"
            f"{_render_llm_disclosure(s.session_id, entry, f'turn{t.index}-event{n}-inputs')}"
            "</details>"
            for n, entry in enumerate(t.timeline)
        ) or "<p class='muted'>No agent activity recorded for this trigger.</p>"
        number = t.trigger.get("number", "")
        actor = t.trigger.get("actor", "")
        blocks.append(
            f"<details id='turn{t.index}'><summary>"
            f"<span class='badge kind-{html.escape(t.kind)}'>#{t.index} "
            f"{html.escape(t.kind)}</span> "
            f"<b>{html.escape(_trigger_kind(t))}</b> "
            f"{html.escape(number)} {html.escape(actor)} "
            f"<span class='muted'>{html.escape(t.timestamp)}</span></summary>"
            f"<p>{trigger_badges}</p><p>{stats}</p>"
            f"<pre>{html.escape(t.prompt)}</pre>{timeline}</details>"
        )
    if not blocks:
        blocks.append("<p class='muted'>No triggers match this filter.</p>")
    return _page(s.session_id, header + "<h2>Triggers</h2>" + "".join(blocks))


def _render_diff(detail, i: int, j: int) -> bytes:
    turns = detail.turns
    table = difflib.HtmlDiff(wrapcolumn=100).make_table(
        turns[i].prompt.splitlines(),
        turns[j].prompt.splitlines(),
        fromdesc=f"#{i} {turns[i].kind}",
        todesc=f"#{j} {turns[j].kind}",
        context=True,
        numlines=3,
    )
    sid = detail.summary.session_id
    body = (
        f"<h1>Prompt diff — {html.escape(sid)}</h1>"
        f"<p><a href='/session/{quote(sid)}'>&larr; back to session</a></p>"
        f"<div class='table-scroll'>{table}</div>"
    )
    return _page(f"diff {sid}", body)


def _render_search(hits: list[tuple[SessionSummary, object, str]], query: str) -> bytes:
    rows = []
    for summary, turn, snippet in hits:
        rows.append(
            "<tr>"
            f"<td><a href='/session/{quote(summary.session_id)}#turn{turn.index}'>"
            f"{html.escape(summary.session_id)}</a></td>"
            f"<td>{html.escape(summary.role)}</td>"
            f"<td>#{turn.index} {html.escape(turn.kind)}</td>"
            f"<td><code>{html.escape(snippet)}</code></td></tr>"
        )
    body = (
        f"<h1>Search: {html.escape(query)}</h1><p><a href='/'>&larr; all sessions</a></p>"
        f"<p class='muted'>{len(rows)} matching trigger(s)</p>"
        "<div class='table-scroll'><table><tr><th>session</th><th>role</th><th>trigger</th><th>match</th></tr>"
        + "".join(rows)
        + "</table></div>"
    )
    return _page(f"search {query}", body)


class _Handler(BaseHTTPRequestHandler):
    run_root: str = DEFAULT_RUN_ROOT
    registry_path: Optional[str] = None
    archive_root: str = ""
    server_version = "ScienceHandsAgentTeamViewer/1.0"

    def log_message(self, fmt: str, *args) -> None:  # quieter default logging
        print(f"[viewer] {self.address_string()} {fmt % args}")

    # -- helpers ---------------------------------------------------------
    def _sessions(self) -> list[SessionSummary]:
        if self.archive_root:
            return discover_archive_sessions(self.archive_root)
        root = Path(os.path.expanduser(self.run_root))
        if root.is_dir() and any(
            (child / "result.json").is_file() for child in root.iterdir()
            if child.is_dir() and not child.is_symlink()
        ):
            return discover_archive_sessions(root)
        return discover_sessions(self.run_root, self.registry_path)

    def _find(self, session_id: str) -> Optional[SessionSummary]:
        # Match against discovered ids only; never build a path from user input.
        for s in self._sessions():
            if s.session_id == session_id:
                return s
        return None

    def _send(self, payload: bytes, content_type: str, code: int = 200) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; script-src 'self'; connect-src 'self'")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def _html(self, payload: bytes, code: int = 200) -> None:
        self._send(payload, "text/html; charset=utf-8", code)

    def _json(self, obj, code: int = 200) -> None:
        self._send(json.dumps(obj, indent=2).encode(), "application/json", code)

    def _not_found(self, what: str) -> None:
        self._html(_page("404", f"<h1>404</h1><p>{html.escape(what)}</p>"), 404)

    def _revision(self) -> str:
        pieces = []
        for summary in self._sessions():
            pieces.append((
                summary.session_id, summary.status, summary.status_detail,
                summary.execution_status, summary.execution_detail, summary.execution_label,
                summary.previous_conversation_failure,
                summary.conversation_note, summary.cost, summary.prompt_tokens,
                summary.completion_tokens, summary.model,
            ))
            if summary.conv_dir:
                events = summary.conv_dir / "events"
                files = [summary.conv_dir / "meta.json"]
                files.extend(sorted(events.glob("event-*.json")))
                for path in files:
                    try:
                        stat = path.stat()
                        pieces.append((path.name, stat.st_size, stat.st_mtime_ns))
                    except OSError:
                        continue
            else:
                pieces.append((summary.last_activity,))
        return hashlib.sha256(repr(pieces).encode()).hexdigest()

    # -- routing ---------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802 (stdlib naming)
        url = urlparse(self.path)
        params = parse_qs(url.query)
        parts = [unquote(p) for p in url.path.split("/") if p]

        if not parts:
            role = (params.get("role") or [""])[0]
            repo = (params.get("repo") or [""])[0]
            sessions = [
                s
                for s in self._sessions()
                if (not role or role in s.role) and (not repo or repo in s.repo)
            ]
            self._html(_render_index(sessions, role, repo))
        elif parts == ["refresh.js"]:
            self._send(REFRESH_JS.encode(), "text/javascript; charset=utf-8")
        elif parts == ["api", "revision"]:
            self._send(self._revision().encode(), "text/plain; charset=utf-8")
        elif parts == ["search"]:
            self._handle_search((params.get("q") or [""])[0])
        elif parts == ["api", "sessions"]:
            self._json([s.to_dict() for s in self._sessions()])
        elif len(parts) == 4 and parts[:2] == ["api", "session"] and parts[3] == "llm-inputs":
            self._handle_llm_inputs(parts[2], params)
        elif len(parts) == 3 and parts[:2] == ["api", "session"]:
            summary = self._find(parts[2])
            if summary is None:
                self._json({"error": "unknown session"}, 404)
            else:
                self._json(load_session_detail(summary).to_dict())
        elif len(parts) >= 2 and parts[0] == "session":
            self._handle_session(parts, params)
        else:
            self._not_found("No such route.")

    def _handle_session(self, parts: list[str], params: dict[str, list[str]]) -> None:
        summary = self._find(parts[1])
        if summary is None:
            self._not_found("Unknown session id.")
            return
        detail = load_session_detail(summary)
        if len(parts) == 2:
            self._html(_render_session(detail, (params.get("kind") or [""])[0]))
            return
        if len(parts) == 3 and parts[2] == "diff":
            try:
                i = int((params.get("i") or ["0"])[0])
                j = int((params.get("j") or ["0"])[0])
            except ValueError:
                self._not_found("Trigger indices must be integers.")
                return
            if not (0 <= i < len(detail.turns) and 0 <= j < len(detail.turns)):
                self._not_found("Trigger index out of range.")
                return
            self._html(_render_diff(detail, i, j))
            return
        self._not_found("No such route.")

    def _handle_llm_inputs(self, session_id: str, params: dict[str, list[str]]) -> None:
        summary = self._find(session_id)
        if summary is None or summary.conv_dir is None:
            self._json({"error": "Unknown session or agent events unavailable."}, 404)
            return
        response_id = (params.get("response_id") or [""])[0]
        log_id = (params.get("log_id") or [""])[0]
        if bool(response_id) == bool(log_id):
            self._json({"error": "Supply exactly one response_id or log_id."}, 400)
            return
        try:
            inputs = load_llm_inputs(summary.conv_dir, response_id=response_id, log_id=log_id)
        except ValueError as error:
            self._json({"error": str(error)}, 422)
            return
        if inputs is None:
            self._json({"error": (
                "LLM inputs unavailable: no readable SDK capture for this call. "
                "Older conversations may have logging disabled; a live capture may still be arriving."
            )}, 404)
            return
        if (params.get("format") or [""])[0] == "html":
            self._send(_render_llm_capture(inputs).encode(), "text/html; charset=utf-8")
        else:
            self._json(inputs)

    def _handle_search(self, query: str) -> None:
        hits = []
        if query:
            needle = query.lower()
            for summary in self._sessions():
                for turn in load_session_detail(summary).turns:
                    pos = turn.prompt.lower().find(needle)
                    if pos >= 0:
                        snippet = turn.prompt[max(0, pos - 60) : pos + 120]
                        hits.append((summary, turn, snippet.replace("\n", " ")))
        self._html(_render_search(hits, query))


def serve(
    run_root: Optional[str] = None,
    registry_path: Optional[str] = None,
    port: int = 8765,
    archive_root: str = "",
) -> None:
    run_root = str(Path(run_root).expanduser()) if run_root is not None else str(paths.run_root())
    # None: the reader merges every repo's registry under the run root.
    registry_path = str(Path(registry_path).expanduser()) if registry_path is not None else None
    handler = type(
        "AgentTeamViewerHandler",
        (_Handler,),
        {"run_root": run_root, "registry_path": registry_path, "archive_root": archive_root},
    )
    # Loopback only: the prompts contain private repo content.
    httpd = ThreadingHTTPServer(("127.0.0.1", port), handler)
    print(
        f"[viewer] serving {os.path.expanduser(archive_root or run_root)} at http://127.0.0.1:{port} "
        "(Ctrl-C to stop)"
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


def main() -> None:
    import argparse

    ap = argparse.ArgumentParser(description="ScienceHands agent prompt viewer")
    ap.add_argument("--run-root", default=None)
    ap.add_argument("--archive-root", default="", help="Benchmark results directory containing task archives")
    ap.add_argument("--registry", default=None)
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args()
    serve(run_root=args.run_root, registry_path=args.registry, port=args.port,
          archive_root=args.archive_root)
