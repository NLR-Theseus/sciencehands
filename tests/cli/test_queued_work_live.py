"""C6: accepted queued work survives an ordinary delivery failure in a live daemon.

A test-owned PATH wrapper makes ``tmux new-session`` fail only for this run's
session until an allow file appears. The daemon, spool, runner, and container
are real. Recovering already-delivered work after a daemon crash (N4/L14) is
out of scope here.
"""

from __future__ import annotations

from contextlib import ExitStack
import json
import os
from pathlib import Path
import shlex
import shutil
import uuid

import pytest

from sciencehands.app import control
from sciencehands.app.data_models import Trigger
from sciencehands.app.session_manager import (
    SessionManager,
    SessionRegistry,
    sanitize_tmux_name,
    tmux_session_exists,
    trigger_to_dict,
)
from tests.live_support import (
    LiveDaemon,
    isolate_live_runtime,
    require_live_environment,
    restore_tmp_path_ownership,
    wait_for_progress,
    wait_for_prompt,
    wait_until,
)


pytestmark = [
    pytest.mark.integration,
    pytest.mark.docker,
    pytest.mark.network,
    pytest.mark.llm,
    pytest.mark.slow,
]

REQUIRED_ENV = (
    "SCIENCEHANDS_LIVE_GH_REPO",
    "SCIENCEHANDS_LIVE_GH_ISSUE",
    "SCIENCEHANDS_AGENT_SERVER_IMAGE",
    "GH_TOKEN",
    "LLM_MODEL",
    "LLM_API_KEY",
    "LLM_BASE_URL",
)


def _user_messages_with(events: Path, marker: str) -> int:
    count = 0
    for path in events.glob("event-*.json"):
        event = json.loads(path.read_text(errors="replace"))
        if (
            event.get("kind") == "MessageEvent"
            and event.get("source") == "user"
            and marker in json.dumps(event)
        ):
            count += 1
    return count


def test_live_spooled_trigger_survives_launch_failure_and_is_delivered_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    require_live_environment(REQUIRED_ENV)
    repo = os.environ["SCIENCEHANDS_LIVE_GH_REPO"]
    issue = int(os.environ["SCIENCEHANDS_LIVE_GH_ISSUE"])
    isolate_live_runtime(tmp_path, monkeypatch)

    registry = SessionRegistry()
    manager = SessionManager(registry=registry, max_cosolvers=1)
    sid = manager._main_session_id(repo)
    tmux_name = sanitize_tmux_name(sid)

    bin_dir = tmp_path / "tmux-fault-bin"
    bin_dir.mkdir()
    allow_file = tmp_path / "tmux-fault-allow"
    injected_log = tmp_path / "tmux-fault-injected"
    tmux_path = shutil.which("tmux")
    assert tmux_path
    wrapper = bin_dir / "tmux"
    wrapper.write_text(
        "#!/bin/sh\n"
        "target_found=0\n"
        'for arg do [ "$arg" = "$SCIENCEHANDS_LIVE_TMUX_TARGET" ] && target_found=1; done\n'
        'if [ "$1" = "new-session" ] && [ "$target_found" -eq 1 ] '
        '&& [ ! -e "$SCIENCEHANDS_LIVE_TMUX_ALLOW_FILE" ]; then\n'
        '  echo injected >> "$SCIENCEHANDS_LIVE_TMUX_INJECTED_LOG"\n'
        '  echo "injected test-owned tmux failure" >&2\n'
        "  exit 1\n"
        "fi\n"
        f"exec {shlex.quote(tmux_path)} \"$@\"\n"
    )
    wrapper.chmod(0o755)

    marker = f"queued-work-{uuid.uuid4().hex}"
    trigger = Trigger(
        kind="issue_created", url=f"https://github.com/{repo}/issues/{issue}",
        title="Live queued-work delivery failure",
        body=(
            f"Respond with {marker} and finish. Do not use tools, modify files, "
            "make GitHub changes, or delegate."
        ),
        actor="integration-test", key=marker, repo=repo, number=issue,
    )

    def injected_failures() -> int:
        return len(injected_log.read_text().splitlines()) if injected_log.exists() else 0

    def spooled_keys() -> list[str]:
        return [item["key"] for item in control.read_spool(repo, owner_role="coadvisor")]

    def cleanup_session() -> None:
        registry.refresh()
        if registry.get_by_id(sid) is not None:
            manager.stop_session(sid)
        (tmp_path / "runs" / sid / "launch.sh").unlink(missing_ok=True)

    with ExitStack() as cleanup:
        cleanup.callback(restore_tmp_path_ownership, tmp_path)
        cleanup.callback(cleanup_session)
        daemon = LiveDaemon.launch(
            tmp_path, repo,
            extra_env={
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "SCIENCEHANDS_LIVE_TMUX_TARGET": tmux_name,
                "SCIENCEHANDS_LIVE_TMUX_ALLOW_FILE": str(allow_file),
                "SCIENCEHANDS_LIVE_TMUX_INJECTED_LOG": str(injected_log),
            },
        )
        cleanup.callback(daemon.stop)
        daemon.wait_started()

        # Accepted work: the same durable spool the daemon writes after polling.
        control.spool_triggers(repo, [trigger_to_dict(trigger)], owner_role="coadvisor")

        # Several consecutive delivery attempts fail; the work must stay queued
        # across each of them, not just the first.
        wait_until(lambda: injected_failures() >= 3, "repeated injected launch failures", timeout=120)
        assert daemon.process.poll() is None, daemon.log()
        assert spooled_keys() == [marker], daemon.log()
        assert not tmux_session_exists(sanitize_tmux_name(sid))

        allow_file.touch()
        workspace = tmp_path / "runs" / sid
        wait_until(lambda: (workspace / "agent_conversations").is_dir(), "launch after restore", timeout=120)
        conversation_id = wait_for_prompt(workspace, 0, marker)
        wait_for_progress(workspace, conversation_id)
        wait_until(lambda: spooled_keys() == [], "spool acknowledgement after delivery", timeout=60)

        events = workspace / "agent_conversations" / conversation_id / "events"
        # Let several more poll cycles pass: an acknowledged trigger must not replay.
        daemon.wait_cycles(3)
        assert _user_messages_with(events, marker) == 1
        assert not list((workspace / "inbox").glob("trigger_*.json"))
