import json
import shutil
import threading
import uuid
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.request import urlopen
from urllib.error import HTTPError
from urllib.parse import urlencode

import pytest

from sciencehands.app import conversation_state
from sciencehands.viewer.server import _Handler

XSS_PROMPT = (
    "## Current Trigger\nKind: issue_comment\nRepo: owner/repo\nIssue: #1\n\n"
    "## Issue Thread Context\n<script>alert('xss')</script>"
)


@pytest.fixture
def run_root(tmp_path: Path) -> Path:
    root = tmp_path / "runs"
    events = root / "sh_cosolver_owner__repo__issue1" / "agent_conversations" / "c1" / "events"
    events.mkdir(parents=True)
    events.parent.joinpath("meta.json").write_text(
        json.dumps({"agent": {"llm": {"model": "m", "api_key": "gAAAAAsecretvalue0123456789"}}})
    )
    for i, payload in enumerate(
        [
            {
                "kind": "SystemPromptEvent",
                "source": "agent",
                "system_prompt": {"type": "text", "text": "sys"},
            },
            {
                "kind": "MessageEvent",
                "source": "user",
                "timestamp": "2026-08-24T00:00:00",
                "llm_message": {"content": [{"type": "text", "text": XSS_PROMPT}]},
            },
            {
                "kind": "MessageEvent",
                "source": "user",
                "timestamp": "2026-08-24T00:01:00",
                "llm_message": {
                    "content": [{"type": "text", "text": "New event: **issue_comment**\nIssue/PR: #1"}]
                },
            },
        ]
    ):
        events.joinpath(f"event-{i:05d}-x.json").write_text(json.dumps(payload))
    return root


@pytest.fixture
def base_url(run_root: Path, tmp_path: Path):
    handler = type(
        "TestHandler",
        (_Handler,),
        {"run_root": str(run_root), "registry_path": str(tmp_path / "none.json")},
    )
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def _get(url: str) -> tuple[int, str]:
    with urlopen(url) as resp:
        return resp.status, resp.read().decode()


def test_index_filters_registry_free_session_and_api_summary(base_url: str):
    code, body = _get(f"{base_url}/?repo=owner%2Frepo")
    assert code == 200
    assert "sh_cosolver_owner__repo__issue1" in body
    code, body = _get(f"{base_url}/api/sessions")
    assert code == 200
    assert json.loads(body)[0]["repo"] == "owner/repo"


def test_reset_pending_is_labeled_in_index_and_api(base_url: str, run_root: Path):
    session_id = "sh_cosolver_owner__repo__issue1"
    conversation_state.write_state(run_root / session_id / "agent_conversations", epoch=1)
    code, body = _get(f"{base_url}/")
    assert code == 200
    assert "Archived conversation (reset pending)" in body
    code, body = _get(f"{base_url}/api/session/{session_id}")
    assert code == 200
    assert json.loads(body)["summary"]["conversation_note"] == "Archived conversation (reset pending)"


def test_session_page_escapes_html_and_filters_trigger_kind(base_url: str):
    code, body = _get(f"{base_url}/session/sh_cosolver_owner__repo__issue1")
    assert code == 200
    assert "<script>alert" not in body
    assert "&lt;script&gt;alert" in body
    assert "issue_comment (2)" in body
    assert body.count("<b>issue_comment</b>") == 2
    assert "<h2>Triggers</h2>" in body
    assert "Turns" not in body

    code, filtered = _get(
        f"{base_url}/session/sh_cosolver_owner__repo__issue1?kind=nothing"
    )
    assert code == 200
    assert "No triggers match this filter." in filtered


def test_unknown_session_is_404(base_url: str):
    with pytest.raises(Exception) as excinfo:
        _get(f"{base_url}/session/../../etc")
    assert "404" in str(excinfo.value)


def test_api_session_is_redacted(base_url: str):
    code, body = _get(f"{base_url}/api/session/sh_cosolver_owner__repo__issue1")
    assert code == 200
    payload = json.loads(body)
    assert payload["agent_config"]["agent"]["llm"]["api_key"] == "[REDACTED]"
    assert [t["kind"] for t in payload["turns"]] == ["initial_trigger", "followup"]


def test_timeline_escapes_tool_output_in_html_and_api(base_url: str, run_root: Path):
    events = run_root / "sh_cosolver_owner__repo__issue1" / "agent_conversations" / "c1" / "events"
    events.joinpath("event-00003-x.json").write_text(json.dumps({
        "kind": "ObservationEvent", "tool_name": "shell", "tool_call_id": "call1",
        "observation": {"text": "<script>alert(1)</script> ghp_" + "a" * 36 + " X-API-KEY: opaquevalue"},
    }))
    _, page = _get(f"{base_url}/session/sh_cosolver_owner__repo__issue1")
    assert "Observation: shell" in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "<script>alert(1)</script>" not in page
    assert "ghp_" not in page
    assert "opaquevalue" not in page
    _, body = _get(f"{base_url}/api/session/sh_cosolver_owner__repo__issue1")
    assert "ghp_" not in body
    assert "opaquevalue" not in body
    assert json.loads(body)["turns"][1]["timeline"][-1]["kind"] == "observation"


def test_revision_changes_when_new_event_arrives(base_url: str, run_root: Path):
    _, page = _get(f"{base_url}/")
    assert "/refresh.js" in page
    _, script = _get(f"{base_url}/refresh.js")
    assert "location.reload" not in script
    assert "morph(document.body" in script
    _, before = _get(f"{base_url}/api/revision")
    events = run_root / "sh_cosolver_owner__repo__issue1" / "agent_conversations" / "c1" / "events"
    events.joinpath("event-00003-x.json").write_text(json.dumps({"kind": "ActionEvent", "tool_name": "shell"}))
    _, after = _get(f"{base_url}/api/revision")
    assert before != after


def test_revision_changes_when_usage_changes_without_events(base_url: str, run_root: Path):
    _, before = _get(f"{base_url}/api/revision")
    usage = run_root / "sh_cosolver_owner__repo__issue1" / "usage.json"
    usage.write_text(json.dumps({"combined": {"cost": 0.42}}))
    _, after = _get(f"{base_url}/api/revision")
    assert before != after


def test_previous_failure_is_visible_separately_and_updates_live(base_url, run_root):
    from sciencehands.app.conversation_health import ConversationHealth, record_outcome

    session_id = "sh_cosolver_owner__repo__issue1"
    root = run_root / session_id / "agent_conversations"
    archived = root / uuid.uuid5(
        uuid.NAMESPACE_URL, conversation_state.conversation_key(session_id, 0)
    ).hex
    (root / "c1").rename(archived)
    record_outcome(archived, ConversationHealth(execution_status="error"))
    conversation_state.write_state(root, epoch=1)
    active = root / uuid.uuid5(
        uuid.NAMESPACE_URL, conversation_state.conversation_key(session_id, 1)
    ).hex
    (active / "events").mkdir(parents=True)

    for route in ("/", f"/session/{session_id}"):
        _, page = _get(base_url + route)
        assert "previous conversation failure" in page
        assert f"{archived.name}: error" in page
        assert "unknown (no observed progress)" in page
    _, body = _get(f"{base_url}/api/session/{session_id}")
    summary = json.loads(body)["summary"]
    assert summary["execution_status"] == "unknown"
    assert summary["previous_conversation_failure"].startswith(archived.name + ": error")
    _, body = _get(f"{base_url}/api/sessions")
    assert json.loads(body)[0]["previous_conversation_failure"]

    _, before = _get(f"{base_url}/api/revision")
    record_outcome(archived, ConversationHealth(execution_status="stuck"))
    _, after = _get(f"{base_url}/api/revision")
    assert before != after

    record_outcome(active, ConversationHealth(execution_status="error"))
    _, body = _get(f"{base_url}/api/session/{session_id}")
    summary = json.loads(body)["summary"]
    assert summary["execution_status"] == "error"
    assert summary["previous_conversation_failure"] == ""


def test_execution_health_is_separate_redacted_and_refreshes_without_events(
    base_url: str, run_root: Path,
):
    from sciencehands.app.conversation_health import (
        ConversationHealth, record_outcome,
    )

    session_id = "sh_cosolver_owner__repo__issue1"
    workspace = run_root / session_id
    conv = workspace / "agent_conversations" / "c1"
    (workspace / "status.json").write_text(json.dumps({
        "status": "idle", "detail": "agent turn complete",
    }))
    _, before = _get(f"{base_url}/api/revision")
    token = "ghp_" + "a" * 36
    record_outcome(conv, ConversationHealth(
        execution_status="error", detail=f"<script>failure</script> {token}",
    ))
    _, after = _get(f"{base_url}/api/revision")
    assert before != after, "outcome-only changes must invalidate SSE revisions"
    record_outcome(conv, ConversationHealth(
        execution_status="error", detail=f"<script>failure</script> {token} updated",
    ))
    _, updated = _get(f"{base_url}/api/revision")
    assert after != updated, "detail-only changes must invalidate SSE revisions"

    for route in ("/", f"/session/{session_id}"):
        _, page = _get(base_url + route)
        assert "runner status" in page
        assert "idle" in page and "agent turn complete" in page
        assert "execution status" in page
        assert "error (no observed progress)" in page
        assert "&lt;script&gt;failure&lt;/script&gt;" in page
        assert "<script>failure" not in page
        assert token not in page
        assert "Current conversation" in page

    _, body = _get(f"{base_url}/api/session/{session_id}")
    summary = json.loads(body)["summary"]
    assert summary["status"] == "idle"
    assert summary["execution_status"] == "error"
    assert token not in summary["execution_detail"]
    _, body = _get(f"{base_url}/api/sessions")
    assert json.loads(body)[0]["execution_status"] == "error"


def test_diff_and_search_routes(base_url: str):
    code, body = _get(f"{base_url}/session/sh_cosolver_owner__repo__issue1/diff?i=0&j=1")
    assert code == 200
    assert "diff" in body.lower()
    code, body = _get(f"{base_url}/search?q=Current+Trigger")
    assert code == 200
    assert "sh_cosolver_owner__repo__issue1" in body


def _add_llm_capture(run_root: Path, response_id: str = "resp-1") -> None:
    events = run_root / "sh_cosolver_owner__repo__issue1" / "agent_conversations" / "c1" / "events"
    events.joinpath("event-00003-x.json").write_text(json.dumps({
        "kind": "ActionEvent", "tool_name": "shell", "llm_response_id": response_id,
        "tool_call_id": "call-1",
    }))
    events.joinpath("event-00004-x.json").write_text(json.dumps({
        "kind": "LLMCompletionLogEvent", "id": "log-1", "model_name": "test-model",
        "usage_id": "agent", "log_data": json.dumps({
            "messages": [{"role": "user", "content": "<script>history</script>"}],
            "kwargs": {"api_key": "opaque-secret", "max_tokens": 4096},
            "response": {"id": response_id},
        }),
    }))


def test_llm_inputs_are_lazy_redacted_and_linked_by_exact_response(base_url: str, run_root: Path):
    _add_llm_capture(run_root, response_id="resp/special&'id")
    _, page = _get(f"{base_url}/session/sh_cosolver_owner__repo__issue1")
    assert "data-llm-inputs=" in page
    assert "LLM inputs (captured SDK log, redacted)" in page
    assert "resp%2Fspecial%26%27id" in page
    assert "history" not in page.replace("full message history", "")
    assert "opaque-secret" not in page
    _, body = _get(f"{base_url}/api/session/sh_cosolver_owner__repo__issue1")
    assert "opaque-secret" not in body
    assert "log_data" not in body
    query = urlencode({"response_id": "resp/special&'id"})
    code, body = _get(f"{base_url}/api/session/sh_cosolver_owner__repo__issue1/llm-inputs?{query}")
    assert code == 200
    data = json.loads(body)
    assert data["log"]["messages"][0]["content"] == "<script>history</script>"
    assert data["log"]["kwargs"] == {"api_key": "[REDACTED]", "max_tokens": 4096}
    _, script = _get(f"{base_url}/refresh.js")
    assert "output.innerHTML = await response.text()" in script
    assert "oldNode.dataset.loaded === 'true'" in script


@pytest.mark.parametrize(
    ("query", "status"),
    [("", 400), ("response_id=x&log_id=y", 400), ("response_id=missing", 404),
     ("log_id=../../etc/passwd", 404)],
)
def test_unavailable_or_invalid_capture_is_explicit(base_url: str, query: str, status: int):
    with pytest.raises(HTTPError) as error:
        _get(f"{base_url}/api/session/sh_cosolver_owner__repo__issue1/llm-inputs?{query}")
    assert error.value.code == status
    assert "error" in json.loads(error.value.read())


def test_capture_by_log_id_and_corrupt_capture_response(base_url: str, run_root: Path):
    _add_llm_capture(run_root)
    url = f"{base_url}/api/session/sh_cosolver_owner__repo__issue1/llm-inputs?log_id=log-1"
    code, body = _get(url)
    assert code == 200
    assert json.loads(body)["log"]["response"]["id"] == "resp-1"
    events = run_root / "sh_cosolver_owner__repo__issue1" / "agent_conversations" / "c1" / "events"
    path = events / "event-00004-x.json"
    event = json.loads(path.read_text())
    event["log_data"] = "{broken"
    path.write_text(json.dumps(event))
    with pytest.raises(HTTPError) as error:
        _get(url)
    assert error.value.code == 422
    assert "malformed" in json.loads(error.value.read())["error"]


def test_readable_capture_is_lazy_escaped_and_preserves_json_api(base_url: str, run_root: Path):
    _add_llm_capture(run_root)
    url = f"{base_url}/api/session/sh_cosolver_owner__repo__issue1/llm-inputs?log_id=log-1"
    _, readable = _get(url + "&format=html")
    assert "Conversation history (1 items, submitted order)" in readable
    assert "1. user / message" in readable
    assert "&lt;script&gt;history&lt;/script&gt;" in readable
    assert "<script>history</script>" not in readable
    assert "Request settings" in readable
    assert "Raw SDK capture (redacted JSON)" in readable
    assert "opaque-secret" not in readable
    _, raw = _get(url)
    assert json.loads(raw)["log"]["messages"][0]["content"] == "<script>history</script>"
    _, page = _get(f"{base_url}/session/sh_cosolver_owner__repo__issue1")
    assert "format=html" in page
    assert "data-llm-content" in page
    assert "&lt;script&gt;history" not in page


def test_responses_capture_renders_unescaped_text_calls_tools_and_output():
    from sciencehands.viewer.server import _render_llm_capture

    payload = {
        "model": "test-model", "usage_id": "agent",
        "log": {
            "llm_path": "responses", "instructions": "System line one\nSystem line two",
            "input": [
                {"type": "message", "role": "user", "content": [
                    {"type": "input_text", "text": "Trigger line one\nTrigger line two"},
                    {"type": "input_image", "image_url": "https://example.test/image"},
                ]},
                {"type": "function_call", "name": "terminal", "call_id": "call-1",
                 "arguments": json.dumps({"command": "echo one\necho two"})},
                {"type": "function_call_output", "call_id": "call-1",
                 "output": json.dumps({"message": "Result line one\nResult line two"})},
                {"type": "reasoning", "encrypted_content": "[REDACTED_ENCRYPTED]",
                 "summary": []},
            ],
            "tools": [{"title": "terminal", "description": "First line\nSecond line"}],
            "kwargs": {"temperature": 1}, "usage_summary": {"prompt_tokens": 123},
            "response": {
                "instructions": "System line one\nSystem line two",
                "output": [{"type": "function_call", "name": "finish",
                            "arguments": '{"message":"Done"}'}],
            },
        },
    }
    rendered = _render_llm_capture(payload)
    readable = rendered.split("<summary>Raw SDK capture")[0]
    assert readable.count("System line one") == 1
    for text in (
        "System line one\nSystem line two", "Trigger line one\nTrigger line two",
        "echo one\necho two", "Result line one\nResult line two",
        "Conversation history (4 items, submitted order)",
        "1. user / message - Trigger line one Trigger line two",
        "2. assistant / function_call / terminal", "3. tool / function_call_output",
        "input_image", "Tool definitions (1)", "Response output",
        "assistant / function_call / finish", "Token usage", "123",
    ):
        assert text in readable
    assert "<pre>Done</pre>" in readable
    assert payload["log"]["input"][1]["arguments"] == '{"command": "echo one\\necho two"}'


@pytest.mark.parametrize("item", [
    {"type": "function_call", "arguments": "{not JSON <script>"},
    {"type": "unknown", "content": [{"custom": "<script>unknown</script>"}]},
    "unexpected text <script>",
])
def test_readable_capture_keeps_unknown_or_malformed_items_as_safe_text(item):
    from sciencehands.viewer.server import _render_llm_capture

    rendered = _render_llm_capture({"log": {"input": [item]}})
    assert "<script>" not in rendered
    assert "&lt;script&gt;" in rendered


def test_chat_output_and_failed_capture_are_readable():
    from sciencehands.viewer.server import _render_llm_capture

    rendered = _render_llm_capture({"log": {
        "messages": [], "response": {"choices": [
            {"message": {"role": "assistant", "content": "Answer line one\nAnswer line two",
                         "tool_calls": [{"function": {"name": "shell", "arguments": '{"cmd":"pwd"}'}}]}},
        ]},
    }})
    assert "Answer line one\nAnswer line two" in rendered
    assert "<pre>pwd</pre>" in rendered
    failed = _render_llm_capture({"log": {"messages": [], "error": {"message": "Timed out"}}})
    assert "Request error" in failed
    assert "Timed out" in failed


def test_archive_index_and_legacy_task_page(run_root: Path, tmp_path: Path):
    archive = tmp_path / "bench"
    for slug in ("one", "two"):
        task = archive / slug
        task.mkdir(parents=True)
        (task / "result.json").write_text(json.dumps({"repo": "owner/repo", "status": "completed"}))
        _add_llm_capture(run_root)
        shutil.copytree(run_root / "sh_cosolver_owner__repo__issue1",
                        task / "agent_sessions" / "sh_cosolver_owner__repo__issue1")
    legacy = archive / "legacy"
    legacy.mkdir()
    (legacy / "result.json").write_text(json.dumps({"repo": "owner/repo"}))
    handler = type("ArchiveHandler", (_Handler,), {"archive_root": str(archive)})
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        _, index = _get(base)
        assert "one:sh_cosolver_owner__repo__issue1" in index
        assert "two:sh_cosolver_owner__repo__issue1" in index
        assert "Agent events unavailable" in index
        _, page = _get(f"{base}/session/legacy:%28unavailable%29")
        assert "Agent events unavailable" in page
        _, body = _get(
            f"{base}/api/session/one:sh_cosolver_owner__repo__issue1/llm-inputs?response_id=resp-1"
        )
        assert json.loads(body)["log"]["response"]["id"] == "resp-1"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)

    live_style_handler = type("ArchiveAsRunRoot", (_Handler,), {"run_root": str(archive)})
    assert [summary.session_id for summary in live_style_handler._sessions(live_style_handler)]
