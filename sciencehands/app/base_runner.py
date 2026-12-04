#!/usr/bin/env python3
"""
Launches and manages OpenHands agent conversations as an Agent Session for one agent.

"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import traceback
import uuid
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, List
from urllib.parse import urlsplit, urlunsplit
import threading

from pydantic import SecretStr
from requests.exceptions import RequestException
from dotenv import dotenv_values

from sciencehands.openhands_utils import FileLoggingVisualizer
from sciencehands.app.data_models import Trigger, AgentRole
from sciencehands.app import control, file_state
from sciencehands.app import container_access
from sciencehands.app import conversation_state
from sciencehands.app import runner_lock
from sciencehands.app.conversation_health import (
    ConversationHealth, read_health, record_outcome, write_json,
)
from sciencehands.app.session_manager import trigger_from_dict
from sciencehands.common import (
    detect_platform,
    load_yaml,
)
from sciencehands.github import (
    load_github_token,
    gh_get,
    fetch_issue_thread,
    format_issue_thread,
    _strip_token_usage_footer,
    DEFAULT_GH_TOKEN_FILE,
    GH_TOKEN_FILE_ENV,
)
from sciencehands.agents import ScienceHandsAgent
from sciencehands import github_host as ghhost
from sciencehands import paths, settings
from sciencehands.mcp_config import (
    CONTAINER_DEVELOPER_OVERLAY_ROOT,
    CONTAINER_MCP_OVERLAY_ROOT,
)
from sciencehands.runtime_status import (
    BUDGET_FILENAME,
    BUDGET_PATH_ENV,
    CONTAINER_BUDGET_DIR,
    RUNTIME_STATUS_ENV,
    runtime_status_enabled,
)
from sciencehands.team.scaffold.scripts.gen_team_json import build_roster

#: The checkout root, or the package's parent when pip-installed. Retained because
#: the developer-overlay probe and the team auto-install are *about* running from a
#: checkout; per-deployment files use paths.sciencehands_home() and package data
#: uses paths.PACKAGE_ROOT instead.
PROJECT_ROOT = paths.repo_root() or paths.PACKAGE_ROOT.parent
# Generic ScienceHands package root in the agent-server image. Team overlays are
# Developer-mode only: when selected, the runner mounts the host checkout at
# CONTAINER_DEVELOPER_OVERLAY_ROOT and uses that as the container package root.
# Its thes_mcp/ is mounted separately at CONTAINER_MCP_OVERLAY_ROOT, which is
# what the {mcp_root} placeholder resolves to (mcp_config.mcp_root_for).
CONTAINER_PACKAGE_ROOT = "/tmp/sciencehands/sciencehands"
# Home directory of the agent-server user (uid=10001 `openhands`) in the image.
CONTAINER_HOME = "/home/openhands"
# Mount point (in-container) of the host dir holding the rotating GitHub App
# installation token. load_github_token() reads DEFAULT_GH_TOKEN_FILE from here,
# as do the git credential helper and the shell exports set up below.
CONTAINER_GH_TOKEN_FILE = DEFAULT_GH_TOKEN_FILE
CONTAINER_AUTH_DIR = str(Path(DEFAULT_GH_TOKEN_FILE).parent)
# A path that cannot exist, handed to SCIENCEHANDS_GH_TOKEN_FILE so
# github._rotating_token() short-circuits and the session's env token wins.
NO_ROTATING_TOKEN_FILE = "/nonexistent/sciencehands_auth/gh_token"
visualizer = FileLoggingVisualizer(log_file="_agent_steps.log")

# How often to poll the inbox/outbox for new triggers or messages. This is a
# compromise between responsiveness and CPU usage. The runner loop sleeps
# for this interval after each iteration.
# Conversations are run in a thread, so the runner loop can pick up new messages 
# while the conversation is still running.
INBOX_OUTBOX_INTERVAL_S = 5

# How often to log a token-usage snapshot while idle between turns.
TOKEN_USAGE_LOG_INTERVAL_S = 40.0


def _developer_overlay_resources(
    *,
    cwd: Optional[Path] = None,
    repo_root: Optional[Path] = None,
) -> tuple[str, list[str]]:
    """Select the developer overlay when a usable checkout is available.

    Args:
        cwd: Override for the current directory.
        repo_root: Override for the source checkout root.

    Returns:
        The container package root and the read-only volume mounts for it: the
        checkout's sciencehands/ and, when present, its thes_mcp/. Team installs
        put MCP servers such as HPC in thes_mcp/, beside sciencehands/, so they
        are only visible in the container through the second mount.
    """
    try:
        source_root = (repo_root or PROJECT_ROOT).resolve()
        current_dir = (cwd or Path.cwd()).resolve()
        if not source_root.exists():
            return CONTAINER_PACKAGE_ROOT, []

        # When the process really is running from a checkout, prefer the live
        # working tree. Otherwise never mount a developer overlay from a random
        # session directory.
        if source_root != current_dir and repo_root is not None:
            return CONTAINER_PACKAGE_ROOT, []

        package_root = source_root / "sciencehands"
        if not package_root.is_dir() or not (package_root / "agents" / "prompts").is_dir():
            print(
                "[runner] developer overlay unavailable; using generic image resources",
                file=sys.stderr,
            )
            return CONTAINER_PACKAGE_ROOT, []

        volumes = [f"{package_root}:{CONTAINER_DEVELOPER_OVERLAY_ROOT}:ro"]
        mcp_root = source_root / "thes_mcp"
        if mcp_root.is_dir():
            volumes.append(f"{mcp_root}:{CONTAINER_MCP_OVERLAY_ROOT}:ro")
        return CONTAINER_DEVELOPER_OVERLAY_ROOT, volumes
    except OSError as e:
        print(
            f"[runner] developer overlay check failed ({e}); using generic image resources",
            file=sys.stderr,
        )
        return CONTAINER_PACKAGE_ROOT, []


ACTIVE_TEAM_FILENAME = "_active_team.json"


@dataclass(frozen=True)
class GitHubAuth:
    """Capture a session's initial GitHub identity and token rotation settings.

    Args:
        token: Initial token used by the session.
        app_auth: Whether a rotating GitHub App token is available.
        token_file: Token lookup path inside the container.
        advisor_identity: Whether the session uses the advisor's own token.
        warning: Optional warning about the selected identity.
    """

    token: str
    app_auth: bool
    token_file: str
    advisor_identity: bool
    warning: Optional[str]


def resolve_github_auth(
    agent_name: str,
    bot_token: str,
    advisor_token: Optional[str],
    auth_dir_host: Path,
) -> GitHubAuth:
    """Select the session's GitHub identity and token rotation behavior.

    The simulated research advisor (Alex) may act as a DISTINCT GitHub identity so
    its comments are authored by Alex, not the bot. That identity only holds if
    NOTHING re-introduces the bot's credentials: ``load_github_token()`` resolves
    the daemon's rotating installation-token file *before* the environment, and
    the App-auth setup re-exports that file's contents into every shell. Both
    carry the bot token, so with App auth live the advisor's comments posted as
    the bot until the file aged past ``STALE_TOKEN_FILE_S``, then as Alex — the
    same tool alternating authorship on file mtime.

    So when the advisor has its own token the session uses that static token
    outright: no rotating-dir mount, no shell refresh, and ``token_file`` points
    at a path that cannot exist so the rotating lookup short-circuits. Safe only
    because ``HUMAN_ADVISOR_GH_TOKEN`` is a PAT and does not expire; every other
    role keeps rotation, whose App tokens die after ~1h.

    Args:
        agent_name: Role starting the session.
        bot_token: Default bot token.
        advisor_token: Optional separate advisor token.
        auth_dir_host: Host directory containing the rotating token file.

    Returns:
        The initial authentication settings and any fallback warning.
    """
    advisor_pat = (advisor_token or "").strip()
    if agent_name == AgentRole.SIMULATED_RESEARCH_ADVISOR and advisor_pat:
        return GitHubAuth(
            token=advisor_pat,
            app_auth=False,
            token_file=NO_ROTATING_TOKEN_FILE,
            advisor_identity=True,
            warning=None,
        )

    warning = None
    if agent_name == AgentRole.SIMULATED_RESEARCH_ADVISOR:
        warning = (
            "HUMAN_ADVISOR_GH_TOKEN unset — falling back to the bot token; Alex's "
            "comments will NOT be distinguishable from the agents' and may cause "
            "trigger loops."
        )

    return GitHubAuth(
        token=bot_token,
        app_auth=(auth_dir_host / "gh_token").is_file(),
        token_file=CONTAINER_GH_TOKEN_FILE,
        advisor_identity=False,
        warning=warning,
    )


def _install_gh_token_wrapper(workspace, gh_host: Optional[str] = None) -> None:
    """Install a gh wrapper that reads the rotating token on each invocation.

    Args:
        workspace: Container workspace in which to install the wrapper.
        gh_host: GitHub host, or None for the default host.
    """
    result = workspace.execute_command("command -v gh")
    real_gh = result.stdout.strip()
    if result.exit_code != 0 or not Path(real_gh).is_absolute() or "\n" in real_gh:
        raise RuntimeError("Cannot install GitHub App gh wrapper: gh must resolve to an absolute binary path")
    if real_gh.endswith("/.sciencehands/bin/gh"):
        raise RuntimeError("Cannot install GitHub App gh wrapper over an existing wrapper")
    script = (
        "#!/bin/sh\n"
        f"token_file={shlex.quote(CONTAINER_GH_TOKEN_FILE)}\n"
        'if ! GH_TOKEN=$(cat "$token_file" 2>/dev/null); then\n'
        '  printf "%s\\n" "GitHub App token is missing or unreadable" >&2\n'
        "  exit 1\n"
        "fi\n"
        'if [ -z "$GH_TOKEN" ]; then\n'
        '  printf "%s\\n" "GitHub App token is empty" >&2\n'
        "  exit 1\n"
        "fi\n"
        "export GH_TOKEN\n"
        'export GITHUB_TOKEN="$GH_TOKEN"\n'
        + (
            ""
            if ghhost.is_dotcom(gh_host)
            else 'export GH_ENTERPRISE_TOKEN="$GH_TOKEN"\n'
            'export GITHUB_ENTERPRISE_TOKEN="$GH_TOKEN"\n'
        )
        + f'exec {shlex.quote(real_gh)} "$@"\n'
    )
    path_export = 'export PATH="$HOME/.sciencehands/bin:$PATH"'
    result = workspace.execute_command(
        'mkdir -p "$HOME/.sciencehands/bin" && '
        f'printf \'%s\' {shlex.quote(script)} > "$HOME/.sciencehands/bin/gh" && '
        'chmod 700 "$HOME/.sciencehands/bin/gh" && '
        f"printf '%s\\n' {shlex.quote(path_export)} >> ~/.bashrc"
    )
    if result.exit_code != 0:
        raise RuntimeError("Failed to install GitHub App gh wrapper")


def _resolve_role_config_filename(agent_name: str) -> str:
    """Select the active team or default role-config filename.

    Args:
        agent_name: Agent role whose configuration is needed.

    Returns:
        The role-config YAML filename.
    """
    active_team_path = paths.PACKAGE_ROOT / ACTIVE_TEAM_FILENAME
    if active_team_path.is_file():
        try:
            active_team = json.loads(active_team_path.read_text(encoding="utf-8"))
            if active_team.get("role") == agent_name and active_team.get("role_config"):
                return active_team["role_config"]
        except (OSError, ValueError):
            pass
    if agent_name == AgentRole.SIMULATED_RESEARCH_ADVISOR:
        return "level1_auto_approve.yaml"
    return "default.yaml"


def stuck_detection_enabled(agent_config: dict) -> bool:
    """Read the role's stuck-detector setting, defaulting to enabled.

    Args:
        agent_config: Role configuration containing an optional boolean setting.

    Returns:
        Whether SDK stuck detection is enabled.
    """
    if "stuck_detection" not in agent_config:
        return True
    value = agent_config["stuck_detection"]
    if not isinstance(value, bool):
        role = agent_config.get("role", "<unknown role>")
        raise RuntimeError(
            f"Invalid stuck_detection in role '{role}': expected a boolean, "
            f"got {value!r}."
        )
    return value


def _extract_combined_metrics(stats):
    """Extract combined metrics from conversation statistics.

    Args:
        stats: Conversation statistics to aggregate.

    Returns:
        The combined metrics, accumulated cost, and token usage.
    """
    combined = stats.get_combined_metrics()
    cost = combined.accumulated_cost or 0.0
    tu = combined.accumulated_token_usage
    return combined, cost, tu


def _is_empty_usage(cost: float, tu) -> bool:
    """Check whether usage contains evidence of a completed LLM call.

    Args:
        cost: Accumulated cost.
        tu: Accumulated token usage, or None.

    Returns:
        True when usage is absent or tokens and cost are zero.
    """
    if tu is None:
        return True
    return tu.prompt_tokens == 0 and tu.completion_tokens == 0 and cost <= 0.0


def _host_reachable_base_url(base_url: Optional[str]) -> Optional[str]:
    """Map an unresolvable Docker-internal LLM URL to host loopback.

    Args:
        base_url: Container-facing LLM URL, or None.

    Returns:
        A host-reachable URL when possible, otherwise the original value.
    """
    if not base_url:
        return base_url
    parsed = urlsplit(base_url)
    hostname = parsed.hostname
    if not hostname or not hostname.endswith("docker.internal"):
        return base_url
    try:
        socket.gethostbyname(hostname)
        return base_url
    except OSError:
        netloc = "127.0.0.1" if parsed.port is None else f"127.0.0.1:{parsed.port}"
        return urlunsplit(parsed._replace(netloc=netloc))


def _probe_llm_api(llm, write_status) -> None:
    """Probe the LLM API and record a crash if the request fails.

    Args:
        llm: LLM configuration used for the probe.
        write_status: Callback for recording runner status and detail.
    """
    from openhands.sdk import Message, TextContent

    probe_llm = llm.model_copy(
        update={
            "timeout": 10,
            "num_retries": 1,
            "max_output_tokens": 1024,
            "stream": False,
            # A reachability check does not need reasoning.  With the budget left
            # on, the SDK sends thinking.budget_tokens = max_output_tokens - 1
            # (1023), below Anthropic's 1024 minimum, and the request is rejected
            # before it reaches the model.
            "extended_thinking_budget": None,
            "reasoning_effort": None,
            "base_url": _host_reachable_base_url(llm.base_url),
        }
    )
    try:
        probe_llm.completion(
            [
                Message(
                    role="user",
                    content=[TextContent(text="Reply with only OK.")],
                )
            ]
        )
    except Exception as e:
        detail = f"unable to reach the LLM API: {e}"
        write_status("crashed", detail)
        raise RuntimeError(detail) from e


def _log_token_usage(
    conversation,
    agent_name: str,
    *,
    label: str = "",
    usage_path: Optional[Path] = None,
) -> None:
    """Log cumulative token usage and optionally persist a nonempty snapshot.

    Args:
        conversation: Conversation whose usage is collected.
        agent_name: Role used in log messages.
        label: Optional label for the snapshot.
        usage_path: Optional destination for the JSON snapshot.
    """
    try:
        # RemoteConversation's cached state can go stale mid-run (an Openhands
        # SDK feature), reporting usage from an earlier point in the turn
        # forever after. A zero-usage check can't catch staleness once the
        # cache has ever been non-zero, so instead force a refresh any time the
        # conversation thread is actively running.
        state = getattr(conversation, "_state", None)
        if state is not None and hasattr(state, "_cached_state"):
            try:
                state._cached_state = None
            except Exception:
                # Best-effort refresh only; keep the original path non-fatal.
                pass

        stats = conversation.conversation_stats
        combined, cost, tu = _extract_combined_metrics(stats)

        prefix = f"[runner] [{agent_name}] tokens"
        if label:
            prefix += f" ({label})"

        # Build per-LLM rows up front so we can reuse for both stdout and JSON.
        per_llm_rows: dict[str, dict[str, float]] = {}
        for uid, m in stats.usage_to_metrics.items():
            u = m.accumulated_token_usage
            per_llm_rows[uid] = {
                "prompt_tokens": u.prompt_tokens if u else 0,
                "completion_tokens": u.completion_tokens if u else 0,
                "cache_read_tokens": u.cache_read_tokens if u else 0,
                "cache_write_tokens": u.cache_write_tokens if u else 0,
                "reasoning_tokens": u.reasoning_tokens if u else 0,
                "cost": m.accumulated_cost or 0.0,
            }

        if tu is None:
            print(f"{prefix}: no usage yet  cost=${cost:.4f}")
        else:
            per_llm_str = ""
            if len(per_llm_rows) > 1:
                parts = [
                    f"{uid}:p={r['prompt_tokens']},c={r['completion_tokens']},$={r['cost']:.4f}"
                    for uid, r in per_llm_rows.items()
                ]
                per_llm_str = "  per_llm=[" + " | ".join(parts) + "]"
            print(
                f"{prefix}: prompt={tu.prompt_tokens} completion={tu.completion_tokens} "
                f"cache_read={tu.cache_read_tokens} cache_write={tu.cache_write_tokens} "
                f"reasoning={tu.reasoning_tokens} cost=${cost:.4f}{per_llm_str}"
            )

        if usage_path is not None:
            # Skip writing a zero snapshot: before the first LLM completion
            # lands there is nothing to report, and writing zeros produces the
            # misleading "(snapshot present but empty)" row in the daemon's
            # aggregated view.
            if _is_empty_usage(cost, tu):
                return
            snapshot = {
                "ts": time.time(),
                "label": label,
                "combined": {
                    "prompt_tokens": tu.prompt_tokens if tu else 0,
                    "completion_tokens": tu.completion_tokens if tu else 0,
                    "cache_read_tokens": tu.cache_read_tokens if tu else 0,
                    "cache_write_tokens": tu.cache_write_tokens if tu else 0,
                    "reasoning_tokens": tu.reasoning_tokens if tu else 0,
                    "cost": cost,
                },
                "per_llm": per_llm_rows,
            }
            try:
                usage_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = usage_path.with_suffix(usage_path.suffix + ".tmp")
                tmp.write_text(json.dumps(snapshot, indent=2))
                tmp.replace(usage_path)
            except OSError as e:
                print(
                    f"[runner] [{agent_name}] usage snapshot write failed: {e}",
                    file=sys.stderr,
                )
    except Exception as e:
        print(f"[runner] [{agent_name}] token usage log failed: {e}", file=sys.stderr)


class _TurnObservation:
    """Track a conversation turn's health and recovery notification."""

    def __init__(
        self, workspace: Path, conv_dir: Optional[Path], agent_name: str
    ) -> None:
        """Initialize the turn observer.

        Args:
            workspace: Session workspace directory.
            conv_dir: Persisted conversation directory, if enabled.
            agent_name: Role executing the turn.
        """
        self.workspace = workspace
        self.conv_dir = conv_dir
        self.agent_name = agent_name
        self.baseline_event_id = ""
        self.baseline_user_event_id = ""
        self.recovery_path: Optional[Path] = None
        self.completion_detail = "conversation outcome unknown"

    def begin(self, trigger: Trigger) -> None:
        """Record the trigger and baseline conversation state for a turn.

        Args:
            trigger: Event initiating the turn.
        """
        from sciencehands.app.recovery_notifications import start_trigger, track_trigger

        self.recovery_path = (
            track_trigger(self.workspace, trigger)
            if self.agent_name == "coadvisor" else None
        )
        if self.recovery_path is not None:
            start_trigger(self.recovery_path)
        if self.conv_dir is not None:
            self.conv_dir.mkdir(parents=True, exist_ok=True)
            baseline = read_health(self.conv_dir)
            self.baseline_event_id = baseline.event_id
            self.baseline_user_event_id = baseline.user_event_id
        self.completion_detail = "conversation outcome unknown"

    def finish(self, error: Optional[BaseException]) -> None:
        """Persist the turn outcome and update any recovery notification.

        Args:
            error: Conversation exception, or None for a normal return.
        """
        from sciencehands.app.recovery_notifications import complete_trigger

        health = read_health(self.conv_dir) if self.conv_dir is not None else ConversationHealth()
        # SDK WebSocket completion can arrive before its status event is flushed
        # through the bind mount. Do not turn that short race into a failure notice.
        if error is None and self.conv_dir is not None:
            deadline = time.monotonic() + 2.0
            while (
                health.execution_status in {"unknown", "running"}
                and time.monotonic() < deadline
            ):
                time.sleep(0.05)
                health = read_health(self.conv_dir)
        if error is not None:
            status = "stuck" if "got stuck" in str(error).lower() else "error"
            detail = f"{type(error).__name__}: {error}"
        else:
            status = (
                health.execution_status
                if (
                    health.event_id != self.baseline_event_id
                    or health.execution_status in {"error", "stuck"}
                ) else "unknown"
            )
            detail = health.detail
            if status == "running":
                status = "unknown"
                detail = "Runner returned without a terminal execution outcome"
        fresh_user = health.user_event_id != self.baseline_user_event_id
        outcome = ConversationHealth(
            status, detail, health.event_id,
            health.observed_steps if fresh_user else 0,
            health.agent_responses if fresh_user else 0,
            health.user_event_id,
        )
        if self.conv_dir is not None:
            record_outcome(self.conv_dir, outcome)
        if status in {"error", "stuck"}:
            self.completion_detail = f"error: {detail or status}"
        elif status in {"finished", "idle"} and (outcome.observed_steps or outcome.agent_responses):
            self.completion_detail = "agent turn complete"
        else:
            self.completion_detail = f"conversation: {outcome.label}"
        if self.recovery_path is not None:
            complete_trigger(
                self.recovery_path,
                conversation_id=self.conv_dir.name if self.conv_dir is not None else "",
                status=status,
                progress=(
                    bool(outcome.observed_steps or outcome.agent_responses)
                    if self.conv_dir is not None else None
                ),
                detail=detail,
            )


class _ConversationRunner:
    """Manage a background conversation thread and its completion state."""

    def __init__(
        self,
        conversation,
        agent_name: str,
        on_error: Optional[Callable[[BaseException, str], None]] = None,
        on_complete: Optional[Callable[[Optional[BaseException]], None]] = None,
        runtime_budget_path: Optional[Path] = None,
    ) -> None:
        """Initialize the background conversation runner.

        Args:
            conversation: Conversation to run.
            agent_name: Role used in log messages.
            on_error: Optional callback receiving an exception and traceback.
            on_complete: Optional callback receiving the turn exception, if any.
            runtime_budget_path: Optional host path for the run deadline.
        """
        self._conversation = conversation
        self._agent_name = agent_name
        self._on_error = on_error
        self._on_complete = on_complete
        self.last_error: Optional[BaseException] = None
        self._runtime_budget_path = runtime_budget_path
        self._thread: Optional[threading.Thread] = None
        self._pause_thread: Optional[threading.Thread] = None
        self._pause_error: Optional[BaseException] = None
        self._run_returned = threading.Event()
        self._exc_holder: list[tuple[BaseException, str]] = []

    @property
    def pause_pending(self) -> bool:
        return self._pause_error is not None or (
            self._pause_thread is not None and self._pause_thread.is_alive()
        )

    def request_pause(self) -> None:
        """Request a step-boundary pause without blocking run-control observation."""
        if self.pause_pending:
            return
        self.check_exception()

        def pause() -> None:
            try:
                self._conversation.pause()
            except BaseException as exc:
                self._pause_error = exc

        self._pause_thread = threading.Thread(target=pause, name="conv-pause", daemon=True)
        self._pause_thread.start()

    def resume(self) -> None:
        """Restart server execution even when the SDK waiter survived the pause."""
        if self.pause_pending:
            raise RuntimeError("Cannot resume before the pending pause completes")
        self.check_exception()
        if self.is_alive:
            # PAUSED is not terminal to RemoteConversation.run's existing waiter.
            self._conversation.run(blocking=False)
        else:
            self.ensure_running("resume")

    @property
    def is_alive(self) -> bool:
        """Check whether the conversation is still accepting work.

        Returns:
            True while the run thread is active, after joining completion callbacks.
        """
        thread = self._thread
        if (
            thread is not None
            and self._run_returned.is_set()
            and thread is not threading.current_thread()
        ):
            thread.join()
        return thread is not None and thread.is_alive()

    def record_completion(
        self, write_status: Callable[[str, str], None], detail: str
    ) -> bool:
        """Write idle status after a conversation thread finishes.

        Args:
            write_status: Callback accepting a status and detail.
            detail: Completion detail used when the thread did not fail.

        Returns:
            True if the thread is still active; otherwise False.
        """
        if self.is_alive:
            return True
        write_status(
            "idle", f"error: {self.last_error}" if self.last_error is not None else detail
        )
        return False

    def ensure_running(self, label: str = "") -> None:
        """Start a conversation thread unless one is already active.

        Args:
            label: Optional label for the run thread and logs.
        """
        if self.is_alive:
            print(
                f"[runner] [{self._agent_name}] thread alive — message injected"
                + (f" ({label})" if label else "")
            )
            return
        # Surface any exception before starting a new thread.
        self.check_exception()
        self._exc_holder = []
        self.last_error = None
        run_returned = threading.Event()
        self._run_returned = run_returned

        def _target() -> None:
            """Run the conversation and record its outcome for the caller."""
            try:
                timeout = settings.numeric_env("SCIENCEHANDS_RUN_TIMEOUT_SECONDS", "9000")
                if runtime_status_enabled() and self._runtime_budget_path is not None:
                    payload = {
                        "conversation_id": str(self._conversation.id),
                        "deadline_unix": (
                            None if timeout == float("inf") else time.time() + timeout
                        ),
                    }
                    temporary = self._runtime_budget_path.with_suffix(".tmp")
                    temporary.write_text(json.dumps(payload, allow_nan=False))
                    temporary.chmod(0o644)
                    temporary.replace(self._runtime_budget_path)
                self._conversation.run(timeout=timeout)
            except BaseException as e:  # noqa: BLE001
                self.last_error = e
                self._exc_holder.append((e, traceback.format_exc(limit=12)))
            finally:
                run_returned.set()
                if self._on_complete is not None:
                    try:
                        self._on_complete(self.last_error)
                    except Exception as outcome_error:
                        print(
                            f"[runner] [{self._agent_name}] outcome persistence failed: "
                            f"{outcome_error}", file=sys.stderr,
                        )
                        if self.last_error is None:
                            self.last_error = outcome_error
                            self._exc_holder.append(
                                (outcome_error, traceback.format_exc(limit=12))
                            )

        self._thread = threading.Thread(
            target=_target,
            name=f"conv-run-{label}" if label else "conv-run",
            daemon=True,
        )
        self._thread.start()
        print(
            f"[runner] [{self._agent_name}] started conversation thread"
            + (f" ({label})" if label else "")
        )

    def check_exception(self) -> None:
        """Surface failed pause requests and consume completed run failures."""
        if self._pause_error is not None:
            raise RuntimeError(f"Pause request failed: {self._pause_error}") from self._pause_error
        if self._exc_holder:
            exc, traceback_text = self._exc_holder[0]
            if isinstance(exc, Exception) and self._on_error is not None:
                try:
                    self._on_error(exc, traceback_text)
                except Exception as callback_error:
                    print(
                        f"[runner] [{self._agent_name}] conversation error callback "
                        f"failed for {type(exc).__name__}: {exc}: {callback_error}\n"
                        f"{traceback.format_exc(limit=12)}",
                        file=sys.stderr,
                    )
                    raise exc
            self._exc_holder.clear()
            raise exc

    def deliver_trigger(
        self, repo: str, issue_number: Optional[int], trigger: Trigger,
        message: str, seen_keys: set[str],
        *, session_id: Optional[str] = None,
    ) -> bool:
        with control.lifecycle_lock(repo):
            if control.read_control(repo).is_held(issue_number, session_id=session_id):
                return False
            self._conversation.send_message(message)
            self.ensure_running(f"{trigger.kind}-#{trigger.number}")
            seen_keys.add(trigger.key)
            return True

    def join(self, timeout: Optional[float] = None) -> None:
        """Block until the active thread finishes, then surface any exception."""
        if self._thread is not None:
            self._thread.join(timeout)
        self.check_exception()


def _apply_ephemeral_run_control(
    mode: control.RunMode,
    held: bool,
    conv_runner: _ConversationRunner,
    write_status: Callable[[str, str], None],
) -> bool:
    if mode is not control.RunMode.RUNNING and not held:
        held = True
        write_status("pausing", f"one-shot task held by `sciencehands {mode.value}`")
        conv_runner.request_pause()
    elif mode is control.RunMode.RUNNING and held and not conv_runner.pause_pending:
        conv_runner.resume()
        held = False
        write_status("running", "one-shot task resumed")

    if held and not conv_runner.pause_pending:
        write_status("paused", "one-shot task held")
    return held


def _notify_coadvisor_of_conversation_error(
    *,
    outbox: Path,
    agent_name: str,
    identity: Optional[str],
    repo: str,
    issue_number: Optional[int],
    conversation_id,
    error: BaseException,
    traceback_text: str,
) -> Optional[Path]:
    """Write a best-effort conversation failure report to the outbox.

    Args:
        outbox: Host outbox directory.
        agent_name: Failing agent's role.
        identity: Optional agent identity.
        repo: Repository in owner/name form.
        issue_number: Associated issue number, if any.
        conversation_id: Identifier of the failed conversation.
        error: Exception raised by the conversation.
        traceback_text: Formatted exception traceback.

    Returns:
        The action file path, or None if skipped or writing failed.
    """
    if agent_name in {"coadvisor", "swe-agent"}:
        return None

    tmp_path: Optional[Path] = None
    try:
        context = [
            f"Agent role: {agent_name}",
            f"Repository: {repo}",
            f"Issue: #{issue_number}" if issue_number is not None else "Issue: none",
            f"Conversation ID: {conversation_id}",
        ]
        if identity:
            context.insert(1, f"Identity: {identity}")
        message = "\n".join(
            [
                "An agent conversation turn terminated without completing.",
                "The runner remains alive and continues watching for new triggers.",
                "",
                *context,
                f"Error: {type(error).__name__}: {error}",
                "",
                "Traceback:",
                "```",
                traceback_text.rstrip(),
                "```",
            ]
        )
        payload = {
            "action": "message_coadvisor",
            "payload": {"message": message},
        }

        outbox.mkdir(parents=True, exist_ok=True)
        timestamp_ms = int(time.time() * 1000)
        action_path = outbox / f"action_{timestamp_ms}.json"
        while action_path.exists():
            timestamp_ms += 1
            action_path = outbox / f"action_{timestamp_ms}.json"
        tmp_path = outbox / f".{action_path.name}.{uuid.uuid4().hex}.tmp"
        tmp_path.write_text(json.dumps(payload, indent=2))
        tmp_path.replace(action_path)
        print(
            f"[runner] [{agent_name}] notified coadvisor of conversation error: "
            f"{action_path.name}"
        )
        return action_path
    except Exception as notify_error:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        print(
            f"[runner] [{agent_name}] failed to notify coadvisor of conversation "
            f"error: {notify_error}",
            file=sys.stderr,
        )
        return None


def _delete_inbox_trigger_file(trigger_file: Path, agent_name: str) -> None:
    """Delete a processed trigger file, logging any filesystem error.

    Args:
        trigger_file: Inbox file to remove.
        agent_name: Role used in error messages.
    """
    try:
        trigger_file.unlink(missing_ok=True)
    except OSError as e:
        print(
            f"[runner] [{agent_name}] failed to delete inbox trigger {trigger_file}: {e}",
            file=sys.stderr,
        )


# ---------------------------------------------------------------------------
# Communication prompts for ScienceHands agents
# ---------------------------------------------------------------------------

TEAM_TRIGGER_KINDS = {"discussion_comment"}
"""Trigger kinds that relate to team management; no GitHub issue thread to fetch."""
INIT_TRIGGER_KEY = "init"
_DEFAULT_TEAM_TRIGGER_TEMPLATE = "team_trigger.aa.txt"


def _team_plan_is_populated(owner: str, repo: str, gh_token: str) -> bool:
    """Check whether the remote team differs from a verified fresh scaffold.

    Args:
        owner: GitHub repository owner.
        repo: GitHub repository name.
        gh_token: Token used to fetch team files.

    Returns:
        True if the team is populated or its state cannot be verified.
    """
    try:
        contents = {}
        for filename in ("team_plan.md", "team.json"):
            response = gh_get(f"/repos/{owner}/{repo}/contents/{filename}", gh_token)
            if response.get("encoding") != "base64":
                raise ValueError(f"Unsupported GitHub content encoding for {filename}")
            encoded = "".join(response["content"].split())
            contents[filename] = base64.b64decode(encoded, validate=True).decode("utf-8")

        if contents["team_plan.md"].strip():
            return True
        roster = json.loads(contents["team.json"])
        if not isinstance(roster, list) or not roster:
            return True
        if not all(isinstance(member, dict) for member in roster):
            return True
        human_logins = [
            member["github_id"]
            for member in roster
            if member.get("personType") == "Human"
        ]
        if not all(isinstance(login, str) and login for login in human_logins):
            return True
        return roster != build_roster(human_logins)
    except (RequestException, RuntimeError, ValueError, KeyError, TypeError, AttributeError) as error:
        print(
            f"[runner] unable to verify fresh team state for {owner}/{repo}; "
            f"skipping team bootstrap: {error}",
            file=sys.stderr,
        )
        return True


def _should_bootstrap_team(
    agent_config: dict,
    trigger: Trigger,
    agent_name: str,
    owner: str,
    repo: str,
    gh_token: str,
) -> bool:
    """Decide whether a trigger needs fresh autonomous team setup.

    Args:
        agent_config: Role configuration.
        trigger: Incoming GitHub trigger.
        agent_name: Role processing the trigger.
        owner: GitHub repository owner.
        repo: GitHub repository name.
        gh_token: Token used to inspect team files.

    Returns:
        True when team assembly instructions should be added.
    """
    if (
        agent_config.get("autonomous_mode") is not True
        or trigger.kind != "discussion_comment"
        or agent_name != "coadvisor"
    ):
        return False
    return not _team_plan_is_populated(owner, repo, gh_token)


def _load_team_trigger_prompt(
    agent_config: dict, *, package_root: Path | None = None
) -> str:
    """Load the configured coadvisor team-trigger prompt.

    Args:
        agent_config: Role configuration selecting the prompt.
        package_root: Optional override for the ScienceHands package root.

    Returns:
        The prompt template text.
    """
    template = str(
        agent_config.get("team_trigger_template", _DEFAULT_TEAM_TRIGGER_TEMPLATE)
    ).strip()
    if not template or Path(template).name != template or "\\" in template:
        raise ValueError("'team_trigger_template' must be a prompt filename")

    prompt_root = package_root if package_root is not None else paths.PACKAGE_ROOT
    prompt_path = prompt_root / "agents" / "prompts" / "coadvisor" / template
    try:
        return prompt_path.read_text(encoding="utf-8")
    except OSError as e:
        raise RuntimeError(
            f"Unable to read team trigger prompt '{template}' at {prompt_path}: {e}"
        ) from e


def build_GitHub_trigger_prompt(
    trigger: Trigger,
    issue_thread_context: str,
    repo_instructions: Optional[str] = None,
    agents_md: Optional[str] = None,
    is_main_role: bool = False,
) -> str:
    """Build the initial prompt for a GitHub trigger.

    Args:
        trigger: Incoming GitHub event.
        issue_thread_context: Issue thread text, empty for team triggers.
        repo_instructions: Optional repository instructions.
        agents_md: Optional AGENTS.md content.
        is_main_role: Whether to instruct the agent to reply on GitHub.

    Returns:
        The assembled prompt.
    """
    trigger_body = _strip_token_usage_footer(trigger.body)
    parts: list[str] = []

    # Dynamic context
    parts.append(f"## Current Trigger")
    parts.append(f"Kind: {trigger.kind}")
    parts.append(f"Repo: {trigger.repo}")
    if trigger.title:
        parts.append(f"Title: {trigger.title}")
    if trigger.number is not None:
        label = "Discussion" if trigger.kind == "discussion_comment" else "Issue"
        parts.append(f"{label}: #{trigger.number}")
    if trigger.actor:
        parts.append(f"Actor: {trigger.actor}")
    if trigger.url:
        parts.append(f"URL: {trigger.url}")
    if trigger.kind == "discussion_comment" and trigger.discussion_comment_id:
        parts.append(f"Discussion comment node id: {trigger.discussion_comment_id}")
    if trigger.review_comment_id:
        parts.append(f"Review comment thread id: {trigger.review_comment_id}")
    if trigger.is_user_mention:
        parts.append("User mention: yes")
    parts.append("")

    if trigger.kind == "discussion_comment":
        parts.append("## Discussion Comment")
        if trigger.discussion_comment_id:
            parts.append(
                "When replying via post_team_discussion_comment, pass "
                f"reply_to_comment_id={trigger.discussion_comment_id}."
            )
        parts.append(trigger_body)
        if issue_thread_context:
            parts.append(f"\n## Discussion Context\n{issue_thread_context}")
    elif trigger.kind in ("cosolver_task", "swe_agent_task"):
        # The delegated task IS the trigger body. When the coadvisor auto-created the
        # tracking Issue, that Issue's body is just this task (marked with the
        # auto-create footer), so also dumping the Issue thread would duplicate the
        # task. Show the task once; include the Issue thread only when it carries more
        # than the auto-created body (i.e. delegation onto an existing Issue).
        parts.append("## Your task")
        parts.append(trigger_body)
        _auto_created = "Automated issue created by the ScienceHands Co-Advisor" in (
            issue_thread_context or ""
        )
        if issue_thread_context and not _auto_created:
            parts.append(f"\n## Issue Thread Context\n{issue_thread_context}")
    else:
        if trigger_body:
            parts.append("## Trigger Message")
            parts.append(trigger_body)
        if issue_thread_context:
            parts.append("## Issue Thread Context")
            parts.append(issue_thread_context)

    if repo_instructions:
        parts.append("\n---\nRepo instructions (.openhands_instructions):")
        parts.append(repo_instructions)
    if agents_md:
        parts.append("\n---\nAGENTS.md:")
        parts.append(agents_md)

    if is_main_role:
        parts.append(
            "\nPost the final response to the originating GitHub thread, tagging others when relevant."
        )
    return "\n".join(parts)


def build_GitHub_IssuePR_message(
    trigger: Trigger, issue_context: str, is_main_role: bool = False
) -> str:
    """Build a follow-up message for an issue, PR, or team event.

    Args:
        trigger: Incoming GitHub event.
        issue_context: Issue thread text, empty for team triggers.
        is_main_role: Whether to instruct the agent to reply on GitHub.

    Returns:
        The assembled follow-up message.
    """
    parts = [f"New event: **{trigger.kind}**"]
    if trigger.title:
        parts.append(f"Title: {trigger.title}")
    if trigger.number is not None:
        label = "Discussion" if trigger.kind == "discussion_comment" else "Issue/PR"
        parts.append(f"{label}: #{trigger.number}")
    if trigger.url:
        parts.append(f"URL: {trigger.url}")
    if trigger.kind == "discussion_comment" and trigger.discussion_comment_id:
        parts.append(f"Discussion comment node id: {trigger.discussion_comment_id}")
    if trigger.review_comment_id:
        parts.append(f"Review comment thread id: {trigger.review_comment_id}")
    if trigger.is_user_mention:
        parts.append("User mention: yes")
    if trigger.actor:
        parts.append(f"From: {trigger.actor}")
    trigger_body = _strip_token_usage_footer(trigger.body)
    if trigger_body:
        parts.append(f"\n---\nMessage:\n{trigger_body}")
    if issue_context:
        parts.append(f"\n---\nThread context:\n{issue_context}")
    if is_main_role:
        parts.append(
            "\nPost the final response to the originating GitHub thread, tagging others when relevant."
        )
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Agent runner
# ---------------------------------------------------------------------------


def _refresh_coadvisor_heartbeat(workspace, repo_dir: str) -> str:
    """Refresh a clean default-branch checkout for a coadvisor heartbeat.

    Args:
        workspace: Container workspace containing the checkout.
        repo_dir: Checkout path inside the container.

    Returns:
        A prompt fragment describing the refresh result and next steps.
    """
    command = f"""set -eu
cd {shlex.quote(repo_dir)}
default=$(git symbolic-ref --short refs/remotes/origin/HEAD)
default=${{default#origin/}}
if [ -n "$(git status --porcelain)" ]; then
    echo "Checkout has local changes; refusing automatic refresh." >&2
    exit 1
fi
if [ "$(git symbolic-ref --short HEAD)" != "$default" ]; then
    echo "Checkout is not on the default branch; refusing to switch branches." >&2
    exit 1
fi
git fetch --quiet origin "$default"
git merge --ff-only FETCH_HEAD
if [ "$(git rev-parse HEAD)" != "$(git rev-parse FETCH_HEAD)" ]; then
    echo "Checkout has local commits; refusing to use it as remote team state." >&2
    exit 1
fi
git rev-parse HEAD
"""
    result = workspace.execute_command(command)
    if result.exit_code != 0:
        detail = f"{result.stdout}\n{result.stderr}".strip()
        print(f"[runner] [coadvisor] heartbeat refresh failed: {detail}", file=sys.stderr)
        return (
            "\n\nHeartbeat checkout refresh FAILED:\n"
            f"{detail}\n"
            "Do not submit roster/plan changes from this stale checkout. Preserve local "
            "work, resolve the checkout state, and safely refresh the default branch "
            "before rereading team.json and team_plan.md and reconciling your changes."
        )
    return (
        "\n\nHeartbeat checkout refreshed from the remote default branch.\n"
        f"{result.stdout.strip()}\n"
        "Capture git rev-parse HEAD as base_commit BEFORE rereading team.json and "
        "team_plan.md. Use that revision when submitting your reconciled update."
    )


def _is_port_free(port: int) -> bool:
    """Probe whether a TCP port can currently bind on all interfaces.

    Args:
        port: TCP port to probe.

    Returns:
        True if binding succeeds; availability may change immediately afterward.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("0.0.0.0", port))
            return True
        except OSError:
            return False


def _find_free_port(start: int, max_tries: int = 50) -> int:
    """Find an available TCP port in a bounded range.

    Args:
        start: First port to check.
        max_tries: Maximum number of consecutive ports to check.

    Returns:
        The first available port.
    """
    for i in range(max_tries):
        candidate = start + i
        if _is_port_free(candidate):
            return candidate
    raise RuntimeError(
        f"no free port found in range {start}-{start+max_tries-1}; "
        f"clean up stale agent-server containers (docker ps | grep agent-server)"
    )


def _agent_spec_fields(
    *,
    role: str,
    execution_environment: str,
    container_package_root: str,
    agent_config: dict,
    identity: Optional[str],
    identity_class: Optional[str],
    llm_model: Optional[str],
    llm_base_url: Optional[str],
    package_root: Optional[Path] = None,
) -> dict:
    """Build comparable fields identifying an agent specification.

    Args:
        role: Agent role.
        execution_environment: Role configuration profile.
        container_package_root: Package root inside the container.
        agent_config: Role configuration to digest.
        identity: Optional agent identity.
        identity_class: Optional identity capability class.
        llm_model: Optional model identifier.
        llm_base_url: Optional LLM API base URL.
        package_root: Optional host package root for active team metadata.

    Returns:
        Specification fields including the role-config digest and team variation.
    """
    root = package_root if package_root is not None else paths.PACKAGE_ROOT
    team_variation = None
    try:
        active = json.loads(
            (root / ACTIVE_TEAM_FILENAME).read_text(encoding="utf-8")
        )
        if isinstance(active, dict):
            team_variation = active.get("variation_id")
    except (OSError, ValueError):
        pass

    return {
        "version": conversation_state.AGENT_SPEC_DIGEST_VERSION,
        "role": role,
        "execution_environment": execution_environment,
        "container_package_root": container_package_root,
        "identity": identity,
        "identity_class": identity_class,
        "llm_model": llm_model,
        "llm_base_url": llm_base_url,
        "team_variation": team_variation,
        "agent_config_digest": conversation_state.canonical_digest(agent_config),
    }


def _conversation_persistence(
    workspace_dir: str, session_key: str, spec_fields: Optional[dict] = None
) -> tuple[Optional[uuid.UUID], Optional[str]]:
    """Configure conversation persistence and validate the active agent spec.

    Args:
        workspace_dir: Host session workspace.
        session_key: Stable key used with the epoch to derive the conversation ID.
        spec_fields: Optional agent specification to compare with the saved state.

    Returns:
        The conversation UUID and volume mount, or (None, None) when disabled.
    """
    if os.getenv("SCIENCEHANDS_PERSIST_CONVERSATIONS", "1") == "0":
        return None, None

    host_conv_dir = Path(workspace_dir) / conversation_state.CONVERSATIONS_DIRNAME
    host_conv_dir.mkdir(parents=True, exist_ok=True)
    # The agent server image runs as non-root (uid=10001 / openhands) and must be
    # able to create conversation subdirs here.
    container_access.grant_agent_dir_access(host_conv_dir)
    container_conv_dir = "/sciencehands/conversations"

    # Stable per-session secret key (generate once, reuse) so secrets embedded in
    # the persisted conversation state can be decrypted on resume.
    state = conversation_state.read_state(host_conv_dir)
    epoch = conversation_state.current_epoch(state)
    saved_digest = state.get("spec_digest")
    epoch_changed = False

    key_file = host_conv_dir / ".oh_secret_key"
    secret_key = ""
    try:
        secret_key = key_file.read_text().strip()
    except OSError:
        pass
    if not secret_key:
        # No existing key means any persisted conversation state was encrypted with
        # a different key and cannot be decrypted. Previously this rmtree'd the
        # stale dirs; now it bumps the epoch instead, which moves us to a fresh
        # conversation id and leaves the undecryptable store on disk for
        # inspection. Same recovery, nothing destroyed. Only bump when something
        # was actually there — on a first run there is no store to step over.
        if any(entry.is_dir() for entry in host_conv_dir.iterdir()):
            epoch += 1
            saved_digest = None  # the new epoch has no conversation to compare to
            epoch_changed = True
            print(
                f"[runner] conversation secret key missing; leaving the old store in "
                f"place and starting epoch {epoch}",
                file=sys.stderr,
            )
        secret_key = os.urandom(32).hex()
        key_file.write_text(secret_key)
        try:
            os.chmod(key_file, 0o600)
        except OSError:
            pass

    if spec_fields is not None:
        if saved_digest is None:
            # First run for this epoch, or a store written before this guard
            # existed: adopt the current spec rather than refusing on a
            # comparison we were never in a position to make.
            conversation_state.write_state(
                host_conv_dir,
                epoch=epoch,
                spec_fields=spec_fields,
                resets=state.get("resets"),
            )
        elif saved_digest != conversation_state.canonical_digest(spec_fields):
            drift = conversation_state.describe_drift(
                state.get("spec_fields") or {}, spec_fields
            )
            raise conversation_state.ConversationSpecMismatch(
                "the persisted conversation was built with a different agent spec, "
                "and the agent server restores the saved one — this runner's agent "
                f"would be ignored:\n{drift}\n"
                "Run `sciencehands reset-conversation --repo OWNER/REPO"
                "` (add --issue N or --session-id ID to select a session) to start "
                "a fresh conversation with the current spec. Use `sciencehands "
                "status --repo OWNER/REPO` to find session IDs. The existing "
                "conversation is kept."
            )
    elif epoch_changed:
        # No spec to record, but the bump itself has to survive: without this the
        # next run reads no state, recomputes epoch 0, and derives the very id
        # whose store we just stepped over.
        conversation_state.write_state(
            host_conv_dir, epoch=epoch, spec_fields=None, resets=state.get("resets")
        )

    os.environ["OH_CONVERSATIONS_PATH"] = container_conv_dir
    os.environ["OH_SECRET_KEY"] = secret_key
    # Epoch 0 reproduces the pre-epoch derivation byte for byte, so upgrading
    # does not restart every live session.
    conversation_id = uuid.uuid5(
        uuid.NAMESPACE_URL, conversation_state.conversation_key(session_key, epoch)
    )

    # Pre-create the per-conversation subdir: the agent-server stats it on
    # first contact and raises FileNotFoundError instead of creating it,
    # rather than the docstring's assumed clean 404-then-create. The server
    # keys this dir by `conversation_id.hex` (32 hex chars, no dashes) —
    # see EventService.conversation_dir — not `str(conversation_id)`.
    conv_subdir = host_conv_dir / conversation_id.hex
    conv_subdir.mkdir(parents=True, exist_ok=True)
    # The agent-server runs as uid=10001; the subdir is created here by the
    # host user. Without an explicit grant uid=10001 has read+execute only —
    # causing save_meta() to fail with PermissionError → 500 on POST
    # /api/conversations.
    container_access.grant_agent_dir_access(conv_subdir)

    return conversation_id, f"{host_conv_dir}:{container_conv_dir}"


def container_home_path(path: str) -> Optional[str]:
    """Resolve an absolute or home-relative path inside the agent container.

    Args:
        path: Absolute or tilde-relative host configuration path.

    Returns:
        The container path, or None for unsupported relative paths.
    """
    if path == "~" or path.startswith("~/"):
        return CONTAINER_HOME + path[1:]
    return path if Path(path).is_absolute() else None


def _agent_credential_volumes(host_tmp: Path) -> list[str]:
    """Prepare credential mounts shared by agent containers and MCP servers.

    Args:
        host_tmp: Host directory for the container-readable secrets copy.

    Returns:
        Docker volume specifications for available credentials and certificates.
    """
    # The agent-server runs as uid=10001 and cannot read a typical 600 source file.
    source_secrets = settings.secrets_env_file()
    settings.validate_numeric_values(settings.read_env_file(source_secrets))
    container_secrets = host_tmp / "secrets.env"
    shutil.copy2(source_secrets, container_secrets)
    container_secrets.chmod(0o644)
    volumes = [f"{container_secrets}:/run/secrets/secrets.env:ro"]

    secrets = dotenv_values(source_secrets)
    # MCP subprocesses load this file themselves rather than inheriting host env.
    corporate_ssl_path = secrets.get("CORPORATE_SSL_PATH")
    if corporate_ssl_path:
        corporate_ca = Path(corporate_ssl_path)
        if not corporate_ca.is_absolute():
            raise ValueError(
                "CORPORATE_SSL_PATH must be an absolute path shared by host and container"
            )
        if not corporate_ca.is_file():
            raise FileNotFoundError(
                f"CORPORATE_SSL_PATH is not a file: {corporate_ca}"
            )
        volumes.append(f"{corporate_ca.resolve()}:{corporate_ca}:ro")
    return volumes


def _agent_credential_copies() -> list[tuple[Path, str]]:
    """HPC credentials to copy into the agent container, as (host source, container path).

    Copied rather than bind-mounted: on native Linux a mount keeps the host owner
    and mode, so uid 10001 cannot read a ``0600`` key, and loosening the host file
    would expose it to every local user. ``container_access.copy_into_container``
    delivers them owned by the agent with modes intact. Copied at session start,
    and again before a new trigger is handled if the host files changed (see
    ``_refresh_agent_credentials``), so a renewed key reaches a running session.
    """
    copies: list[tuple[Path, str]] = []
    sfapi_host = paths.sciencehands_home() / ".superfacility"
    if sfapi_host.exists():
        copies.append((sfapi_host, str(sfapi_host)))
    if Path("/work/ssh").exists():
        copies.append((Path("/work/ssh"), "/work/ssh"))

    secrets = dotenv_values(settings.secrets_env_file())
    # The HPC MCP server reads SFAPI_KEY_PATH verbatim inside the container. If that
    # path is absent there, sfapi_client falls back to globbing ~/.superfacility with
    # the absolute path and every tool fails with "Non-relative patterns are unsupported".
    sfapi_key_path = secrets.get("SFAPI_KEY_PATH")
    if sfapi_key_path:
        sfapi_key = Path(sfapi_key_path).expanduser()
        container_key = container_home_path(sfapi_key_path)
        if container_key is None:
            print(
                f"[runner] SFAPI_KEY_PATH must be absolute or ~-relative; "
                f"not copying {sfapi_key_path!r}",
                file=sys.stderr,
            )
        elif not sfapi_key.exists():
            print(
                f"[runner] SFAPI_KEY_PATH does not exist on the host: {sfapi_key}",
                file=sys.stderr,
            )
        elif not (sfapi_host.exists() and Path(container_key).is_relative_to(sfapi_host)):
            copies.append((sfapi_key.resolve(), container_key))
    return copies


def _refresh_agent_credentials(
    container_id: Optional[str],
    copies: list[tuple[Path, str]],
    copied_stamp: Optional[tuple],
    agent_name: str,
    *,
    copy: Callable = container_access.copy_into_container,
) -> Optional[tuple]:
    """Copy the HPC credentials into the container if they changed on the host.

    ``copied_stamp`` is the ``container_access.copies_stamp`` the container
    holds, or None if nothing was copied yet. Returns the new stamp, or None if
    the copy failed, so the next call tries again. Warns rather than fails: only
    HPC tools need these, and every other role must still run.
    """
    if not copies:
        return copied_stamp
    stamp = container_access.copies_stamp(copies)
    if stamp == copied_stamp:
        return copied_stamp
    try:
        copy(container_id, copies)
    except (OSError, RuntimeError, subprocess.SubprocessError) as e:
        print(
            f"[runner] [{agent_name}] HPC credentials unavailable in the "
            f"container: {e}",
            file=sys.stderr,
        )
        return None
    if copied_stamp is not None:
        print(f"[runner] [{agent_name}] HPC credentials changed on the host; copied them again")
    return stamp


def _wait_for_control(repo: str, issue_number: Optional[int], session_id: Optional[str] = None) -> None:
    while control.read_control(repo).is_held(issue_number, session_id=session_id):
        time.sleep(INBOX_OUTBOX_INTERVAL_S)


@contextmanager
def _controlled_workspace(repo: str, issue_number: Optional[int], workspace_dir: str, **kwargs):
    from openhands.workspace import DockerWorkspace

    session_id = Path(workspace_dir).name
    while True:
        _wait_for_control(repo, issue_number, session_id)
        with ExitStack() as cleanup:
            workspace = cleanup.enter_context(DockerWorkspace(**kwargs))
            container_id = getattr(workspace, "_container_id", None)
            if not container_id:
                raise RuntimeError("Agent workspace did not provide a container ID")
            (Path(workspace_dir) / "container.id").write_text(container_id.strip())
            with control.lifecycle_lock(repo):
                held = control.read_control(repo).is_held(
                    issue_number, session_id=session_id
                )
            if held:
                continue
            yield workspace
            return


def run_agent_session(
    repo: str,
    initial_trigger: Optional[Trigger],
    agent_role_config: Optional[str],
    execution_environment: str,
    workspace_dir: str,
    inbox_dir: str,
    agent_name: str = "default",
    is_main_role: bool = False,
    identity: Optional[str] = None,
    identity_class: Optional[str] = None,
    issue_number: Optional[int] = None,
) -> None:
    """Launch an agent session and process its triggers until shutdown.

    Args:
        repo: GitHub repository in owner/name form.
        initial_trigger: Initial event, or None to initialize without one.
        agent_role_config: Optional role-config filename override.
        execution_environment: Profile selected from the role configuration.
        workspace_dir: Host directory for session state and artifacts.
        inbox_dir: Host directory for incoming trigger files.
        agent_name: Role of the agent to run.
        is_main_role: Whether prompts should request a final GitHub reply.
        identity: Optional team identity.
        identity_class: Optional identity capability class.
        issue_number: Optional issue for per-issue run control.
    """
    from openhands.sdk import (
        LLM,
        Conversation,
        RemoteConversation,
        get_logger,
    )
    from openhands.sdk.conversation.exceptions import ConversationRunError
    session_id = Path(workspace_dir).name
    _wait_for_control(repo, issue_number, session_id)
    settings.validate_numeric_values(os.environ)

    # from openhands.sdk.conversation import get_agent_final_response

    logger = get_logger(f"sciencehands.{agent_name}")

    # Host dir holding the daemon's rotating GitHub App installation token.
    auth_dir_host = Path(
        os.getenv("SCIENCEHANDS_AUTH_DIR", str(Path.home() / ".sciencehands_auth"))
    )
    auth: GitHubAuth = resolve_github_auth(
        agent_name,
        os.environ["GH_TOKEN"],
        os.getenv("HUMAN_ADVISOR_GH_TOKEN"),
        auth_dir_host,
    )
    gh_token = auth.token
    app_auth = auth.app_auth
    if auth.warning:
        print(f"[runner] [{agent_name}] {auth.warning}", file=sys.stderr)
    if auth.advisor_identity:
        # Pin every in-container token lookup — MCP servers via
        # load_github_token(), the terminal tool via ~/.bashrc — to a path that
        # cannot exist, so the bot's rotating token can never win over the PAT.
        os.environ[GH_TOKEN_FILE_ENV] = auth.token_file
        print(
            f"[runner] [{agent_name}] own identity: rotation suppressed "
            f"({GH_TOKEN_FILE_ENV}={auth.token_file})"
        )
    # Make the chosen identity the token for THIS runner process too. The SDK
    # `secrets` only reach the terminal/bash tool — MCP servers (which post
    # comments via load_github_token() → GITHUB_TOKEN/GH_TOKEN) inherit the
    # container/process env instead. Without this, Alex's `gh` (secrets-injected)
    # posts as itself while its MCP comments post as the inherited bot token.
    # Forwarded into the container below so every process — terminal AND MCP —
    # shares one identity.
    os.environ["GH_TOKEN"] = gh_token
    os.environ["GITHUB_TOKEN"] = gh_token
    # Which GitHub this deployment talks to. Off github.com this also sets GH_HOST
    # and the enterprise token names the gh CLI reads there; on github.com it adds
    # nothing, so existing deployments are unchanged.
    gh_host = ghhost.github_host()
    host_env = ghhost.gh_cli_env(gh_token, gh_host)
    os.environ.update(host_env)
    llm_api_key = os.environ["LLM_API_KEY"]
    # N.b. this will get overriden by YAML config model, if uncommented there,
    # and this differs.
    llm_model = os.getenv("LLM_MODEL")
    llm_base_url = os.getenv("LLM_BASE_URL")
    # OH appends /v1/model/info to base URL, avoid //v1/model/info
    llm_base_url = llm_base_url.rstrip("/") if llm_base_url else llm_base_url
    server_image = (
        os.getenv("SCIENCEHANDS_AGENT_SERVER_IMAGE") or settings.DEFAULT_AGENT_SERVER_IMAGE
    )
    host_port = int(settings.numeric_env("SCIENCEHANDS_AGENT_SERVER_PORT"))
    # Deterministic, session-unique offset. Python's hash() is salted per
    # process so the previous `hash(f"{agent_name}_{repo}")` gave a different
    # number every launch — that worked fine for one cosolver per repo, but
    # under the new per-issue scoping two cosolvers in the same repo can
    # land on the same host port by chance (~1/100) and the second
    # DockerWorkspace bind fails. Hashing the workspace_dir basename
    # (which already encodes the issue number, e.g.
    # ``sh_cosolver_<repo>__issue22``) gives a stable per-session offset
    # across the full agent-port range, with collision probability ~0.1%.
    session_key = os.path.basename(workspace_dir.rstrip("/")) or f"{agent_name}_{repo}"
    port_offset = (
        int.from_bytes(hashlib.sha256(session_key.encode()).digest()[:4], "big") % 1000
    )
    preferred_port = host_port + port_offset

    # If a stale Docker container (or anything else) is already bound to the
    # deterministic preferred port, scan forward for the next free one
    # instead of crashing. The preferred port stays stable across launches,
    # so under normal operation the same session always lands on the same
    # port; this fallback only fires when something is actually holding it.
    agent_port = _find_free_port(preferred_port, max_tries=50)
    if agent_port != preferred_port:
        print(
            f"[runner] preferred port {preferred_port} already in use; "
            f"falling back to {agent_port}. If this persists, free the port "
            f'with: docker ps --filter "publish={preferred_port}" '
            f"--format '{{{{.ID}}}} {{{{.Names}}}}'  &&  "
            f"docker rm -f <id>",
            file=sys.stderr,
        )

    owner, repo_name = repo.split("/", 1)
    config_filename = agent_role_config or _resolve_role_config_filename(agent_name)
    config_path = (
        paths.PACKAGE_ROOT
        / "agents"
        / "config"
        / agent_name
        / config_filename
    )
    agent_config = load_yaml(config_path)
    if not isinstance(agent_config, dict) or not agent_config:
        raise RuntimeError(
            f"Invalid or empty role config for '{agent_name}' at {config_path}"
        )
    inbox_path = Path(inbox_dir)
    inbox_path.mkdir(parents=True, exist_ok=True)
    host_outbox = Path(workspace_dir) / "outbox"
    host_outbox.mkdir(parents=True, exist_ok=True)
    status_file = Path(workspace_dir) / "status.json"

    def _write_status(status: str, detail: str = "") -> None:
        """Persist the runner's current status and timestamp.

        Args:
            status: Runner lifecycle state.
            detail: Optional status detail.
        """
        write_json(status_file, {"status": status, "detail": detail, "ts": time.time()})

    host_tmp = Path(tempfile.mkdtemp(prefix=f"sh-{agent_name}-"))

    # KEYWORD = "async"
    # ASYNC_COMMS_MODE = False

    # --- Build initial prompt ---
    if initial_trigger:
        trigger = initial_trigger
    else:
        trigger = Trigger(
            kind="init",
            url="",
            title="Session initialized",
            body=None,
            actor=None,
            key="init",
            repo=repo,
            number=None,
        )

    # Fetch issue context when applicable.
    # Discussion numbers aren't GitHub issue numbers, so skip fetching their thread.
    issue_context = ""
    if trigger.kind not in TEAM_TRIGGER_KINDS and trigger.number is not None:
        _write_status("starting", "fetching issue context")
        try:
            # A separate GitHub API call is made to fetch the issue thread, using the provided token.
            thread = fetch_issue_thread(owner, repo_name, trigger.number, gh_token)
            issue_context = format_issue_thread(thread, use_thread=False)
        except Exception as e:
            issue_context = f"(failed to fetch issue #{trigger.number}: {e})"

    prompt = build_GitHub_trigger_prompt(
        trigger=trigger, issue_thread_context=issue_context, is_main_role=is_main_role
    )
    if _should_bootstrap_team(
        agent_config, trigger, agent_name, owner, repo_name, gh_token
    ):
        team_trigger = _load_team_trigger_prompt(agent_config)
        prompt = f"{prompt}\n\n{team_trigger.strip()}"

    # --- LLM + Workspace + Agent ---
    _write_status("starting", "launching OpenHands workspace")
    llm = LLM(
        usage_id=f"sh_{agent_name}_{repo.replace('/', '_')}",
        model=llm_model,
        base_url=llm_base_url,
        api_key=SecretStr(llm_api_key),
        drop_params=True,
        log_completions=True,
        log_completions_folder=str(Path(workspace_dir) / "llm_completions"),
    )
    _probe_llm_api(llm, _write_status)

    volumes = _agent_credential_volumes(host_tmp)
    runtime_budget_path = None
    if runtime_status_enabled():
        runtime_budget_dir = Path(workspace_dir) / "runtime-status"
        runtime_budget_dir.mkdir(parents=True, exist_ok=True)
        runtime_budget_dir.chmod(0o755)
        runtime_budget_path = runtime_budget_dir / BUDGET_FILENAME
        volumes.append(f"{runtime_budget_dir.resolve()}:{CONTAINER_BUDGET_DIR}:ro")
        os.environ[BUDGET_PATH_ENV] = f"{CONTAINER_BUDGET_DIR}/{BUDGET_FILENAME}"

    # Resolved before the persistence call below, which needs
    # container_package_root to fingerprint the agent spec. It reads only env and
    # the filesystem, so hoisting it changes nothing else.
    container_package_root, developer_overlay_volumes = _developer_overlay_resources()

    agent_builder = ScienceHandsAgent(
        role=agent_name,
        execution_environment=execution_environment,
        docker_volume=container_package_root,
        project_root=f"/workspace/project/{repo_name}",
        agent_config=agent_config,
        identity_class=identity_class,
        identity=identity,
    )
    effective_agent_model = agent_builder.effective_agent_model(llm_model)

    # Persist the agent's conversation on the host so a resumed session (after a
    # crash / kill) keeps its prior conversation history instead of starting cold.
    # The spec fields are the same inputs handed to ScienceHandsAgent below; the
    # agent itself is not built until after the container is up, and a resumed
    # conversation would ignore it anyway — hence the guard.
    spec_fields = _agent_spec_fields(
        role=agent_name,
        execution_environment=execution_environment,
        container_package_root=container_package_root,
        agent_config=agent_config,
        identity=identity,
        identity_class=identity_class,
        llm_model=effective_agent_model,
        llm_base_url=llm_base_url,
    )
    conversation_id, conv_volume = _conversation_persistence(
        workspace_dir, session_key, spec_fields
    )
    if developer_overlay_volumes:
        volumes.extend(developer_overlay_volumes)
        # container_package_root is threaded into each role's mcpServers command via
        # the {package_root} and {mcp_root} placeholders (mcp_config.py) — MCP subprocesses get a
        # scrubbed env (HOME/LOGNAME/PATH/SHELL/TERM/USER only), so neither `docker -e`
        # (forward_env) nor ~/.bashrc reaches them; only an explicit `export ... && `
        # in the launch command itself does.
        print(
            f"[runner] [{agent_name}] developer prompt/skill overlay enabled: "
            f"{CONTAINER_DEVELOPER_OVERLAY_ROOT}"
        )
    if app_auth:
        # Mount the DIRECTORY, never the file: rotation is an atomic rename, which
        # swaps the inode — a file-level bind mount pins the original inode, so
        # agents would keep reading the very first token long after it expired.
        container_auth_dir = auth_dir_host / "container"
        if not (container_auth_dir / "gh_token").is_file():
            raise RuntimeError(
                "Container-readable GitHub App token is missing; restart the "
                "daemon with the updated token publisher before launching agents."
            )
        volumes.append(f"{container_auth_dir}:{CONTAINER_AUTH_DIR}:ro")
        print(
            f"[runner] [{agent_name}] GitHub App auth: mounting rotating token dir "
            f"{container_auth_dir} -> {CONTAINER_AUTH_DIR}"
        )
    forward_env = [
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_HEADERS",
        "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL",
        "OTEL_SERVICE_NAME",
        "MCP_TOOL_TIMEOUT_SECONDS",
        "GH_TOKEN",
        "GITHUB_TOKEN",
        RUNTIME_STATUS_ENV,
        BUDGET_PATH_ENV,
    ]
    # GH_HOST / SCIENCEHANDS_GITHUB_HOST / *_ENTERPRISE_TOKEN, present only off
    # github.com. Taken from host_env, never from the shell, so an unrelated
    # enterprise token in the operator's environment cannot leak into agents.
    forward_env += [k for k in host_env if k not in forward_env]
    if os.environ.get(ghhost.API_BASE_ENV):
        forward_env.append(ghhost.API_BASE_ENV)
    if auth.advisor_identity:
        forward_env.append(GH_TOKEN_FILE_ENV)
    if conv_volume:
        volumes.append(conv_volume)
        # Copied into the container by DockerWorkspace (values set in this process
        # by _conversation_persistence).
        forward_env += ["OH_CONVERSATIONS_PATH", "OH_SECRET_KEY"]
        print(
            f"[runner] [{agent_name}] conversation persistence on "
            f"(id={conversation_id}); resumes prior history on restart"
        )

    with _controlled_workspace(
        repo, issue_number, workspace_dir,
        server_image=server_image,
        host_port=agent_port,
        forward_env=forward_env,
        platform=detect_platform(),
        volumes=volumes
        #detach_logs=False
    ) as workspace:
        # Before any MCP server starts: they read these at launch. Copied again
        # before each new trigger if the host files changed.
        credential_copies = _agent_credential_copies()
        credential_stamp = _refresh_agent_credentials(
            getattr(workspace, "_container_id", None), credential_copies, None, agent_name,
        )

        # Set up container: credentials + repo clone
        auth_url = ghhost.clone_url(
            f"{owner}/{repo_name}", None if app_auth else gh_token, gh_host
        )
        if app_auth:
            # App installation tokens expire in ~1h, so never bake one into
            # ~/.git-credentials — a long session's `git push` would fail partway
            # through. This helper re-reads the mounted token on every git call.
            cred_helper = (
                "!f() { echo username=x-access-token; "
                f"echo password=$(cat {CONTAINER_GH_TOKEN_FILE}); }}; f"
            )
            workspace.execute_command(
                f"git config --global credential.helper '{cred_helper}'"
            )
        else:  # a static token that never rotates: the advisor's own identity
            workspace.execute_command("git config --global credential.helper store")
            workspace.execute_command(
                f"echo '{ghhost.credential_url(gh_token, gh_host)}' > ~/.git-credentials"
            )
        workspace.execute_command("git config --global user.name 'ScienceHands Agent'")
        workspace.execute_command(
            "git config --global user.email 'sciencehands@noreply.github.com'"
        )
        workspace.execute_command(f"echo 'export GH_TOKEN={gh_token}' >> ~/.bashrc")
        workspace.execute_command(f"echo 'export GITHUB_TOKEN={gh_token}' >> ~/.bashrc")
        if not ghhost.is_dotcom(gh_host):
            # Point gh, git, and the MCP servers in the container at the same host.
            # gh honors GH_TOKEN on github.com only; elsewhere it reads
            # GH_ENTERPRISE_TOKEN, so the token is exported under both names.
            for name in ("GH_HOST", ghhost.HOST_ENV):
                workspace.execute_command(f"echo 'export {name}={gh_host}' >> ~/.bashrc")
            for name in ("GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"):
                workspace.execute_command(f"echo 'export {name}={gh_token}' >> ~/.bashrc")
        if auth.advisor_identity:
            workspace.execute_command(
                f"echo 'export {GH_TOKEN_FILE_ENV}={auth.token_file}' >> ~/.bashrc"
            )
        if app_auth:
            _install_gh_token_wrapper(workspace, gh_host)
        # The team Identity this instance embodies, so its GitHub comments can be
        # signed with it (read by post_issue_PR_comment). Absent for generic
        # cosolvers, swe-agents, and the coadvisor. Sourced by `bash -lc` like GH_TOKEN.
        if identity:
            # Quote both levels: the exported VALUE (so a space/metachar can't break
            # the export when ~/.bashrc is sourced) and the whole `echo` argument (so
            # `identity` can't break out of the command). `identity` comes from the
            # LLM-chosen delegation payload, so treat it as untrusted.
            export_line = f"export SCIENCEHANDS_IDENTITY={shlex.quote(identity)}"
            workspace.execute_command(f"echo {shlex.quote(export_line)} >> ~/.bashrc")
        # Always export the agent role so post_issue_PR_comment can sign comments
        # for roles that don't carry a per-cosolver identity (coadvisor, simulated_research_advisor).
        role_export = f"export SCIENCEHANDS_AGENT_ROLE={shlex.quote(agent_name)}"
        workspace.execute_command(f"echo {shlex.quote(role_export)} >> ~/.bashrc")
        # In static heartbeat mode the coadvisor must not pace the heartbeat, so
        # ablate `schedule_next_heartbeat` in its MCP server. We reuse the standard
        # ablation knob (SCIENCEHANDS_ABLATE_TOOLS → parse_ablate), merging with any
        # existing value. Sourced by the MCP server's `bash -lc`, same as GH_TOKEN.
        if (
            str(agent_config.get("heartbeat_mode", "dynamic")).strip().lower()
            == "static"
        ):
            workspace.execute_command(
                "echo 'export SCIENCEHANDS_ABLATE_TOOLS="
                '"schedule_next_heartbeat${SCIENCEHANDS_ABLATE_TOOLS:+,$SCIENCEHANDS_ABLATE_TOOLS}"'
                "' >> ~/.bashrc"
            )
        # workspace.execute_command(f"echo 'export PROJECT_ROOT={CONTAINER_PROJECT_ROOT}' >> ~/.bashrc")

        # Clone repo into /workspace/project/<repo_name> — the agent's working directory
        workspace.execute_command(
            f"git clone {auth_url} /workspace/project/{repo_name} 2>&1"
        )
        print(
            f"[runner] container /workspace/project/{repo_name} contents: {workspace.execute_command(f'ls /workspace/project/{repo_name}/ 2>&1')}"
        )
        print(
            f"[runner] git status: {workspace.execute_command(f'cd /workspace/project/{repo_name} && git status 2>&1')}"
        )

        # Create outbox directory inside container for agent → host communication
        workspace.execute_command("mkdir -p /workspace/outbox")

        # Symmetric to the daemon's "[outbox] launch_cosolver" log: confirms the
        # Identity survived all the way to agent construction. If these are None here
        # but non-None in the outbox log, the plumbing dropped them; if the export
        # says "not set" the cosolver's comments won't be signed.
        print(
            f"[runner] building {agent_name} agent: identity={identity!r} "
            f"identity_class={identity_class!r} "
            f"(SCIENCEHANDS_IDENTITY {'exported' if identity else 'not set'})"
        )

        agent = agent_builder.create(llm=llm)

        otel_exporter_otlp_traces_endpoint = os.getenv(
            "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", ""
        )
        otel_exporter_otlp_traces_headers = os.getenv(
            "OTEL_EXPORTER_OTLP_TRACES_HEADERS", ""
        )
        otel_exporter_otlp_traces_protocol = os.getenv(
            "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL", ""
        )
        otel_service_name = os.getenv("OTEL_SERVICE_NAME", "")

        otel_secrets = {
            "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": otel_exporter_otlp_traces_endpoint,
            "OTEL_EXPORTER_OTLP_TRACES_HEADERS": otel_exporter_otlp_traces_headers,
            "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": otel_exporter_otlp_traces_protocol,
            "OTEL_SERVICE_NAME": otel_service_name,
        }

        def _mask_headers(h: str) -> str:
            """Redact x-api-key values in comma-separated headers.

            Args:
                h: Comma-separated header assignments.

            Returns:
                Header assignments with API key values masked.
            """
            if not h:
                return ""
            parts = []
            for p in h.split(","):
                if p.lower().startswith("x-api-key="):
                    parts.append("x-api-key=***")
                else:
                    parts.append(p)
            return ",".join(parts)

        otel_endpoint = otel_exporter_otlp_traces_endpoint
        otel_headers = otel_exporter_otlp_traces_headers

        print("[runner] OTEL config (host):")
        print(f"  endpoint: {otel_endpoint}")
        print(f"  headers:  {_mask_headers(otel_headers)}")
        print(f"  protocol: {otel_exporter_otlp_traces_protocol}")
        print(f"  service:  {otel_service_name}")

        detect_stuck = stuck_detection_enabled(agent_config)
        print(f"[runner] [{agent_name}] stuck detection: "
              f"{'enabled' if detect_stuck else 'disabled'}")

        conversation = Conversation(
            agent=agent,
            workspace=workspace,
            # Reuse the deterministic per-session id so the server resumes the
            # persisted conversation (re-syncing prior events) instead of starting
            # a fresh one; None (persistence disabled) keeps the old behavior.
            conversation_id=conversation_id,
            secrets={
                "LLM_API_KEY": llm_api_key,
                # Set BOTH names to the chosen identity's token. `gh`/git read
                # GH_TOKEN, but load_github_token() (used by the comment MCPs)
                # prefers GITHUB_TOKEN — if only GH_TOKEN is set here, Alex's `gh`
                # (terminal) posts as itself while its MCP comments post as the bot.
                # !!!!!!!!
                # WARNING: For GitHub App installations, this token may rotate and become invalid.
                # The wrapper _install_gh_token_wrapper around `gh` ensures that the token is
                # correctly set for GitHub CLI commands.
                # !!!!!!!!
                "GH_TOKEN": gh_token,
                "GITHUB_TOKEN": gh_token,
                # Off github.com, gh in the terminal reads these names instead.
                **(
                    {"GH_ENTERPRISE_TOKEN": gh_token, "GITHUB_ENTERPRISE_TOKEN": gh_token}
                    if not ghhost.is_dotcom(gh_host)
                    else {}
                ),
                **otel_secrets,
            },
            visualizer=visualizer,
            stuck_detection=detect_stuck,
        )

        assert isinstance(conversation, RemoteConversation)

        # Write conversation ID and model to container so the MCP tool can query
        # the local agent server (localhost:8000) for real-time per-call stats.
        try:
            workspace.execute_command(
                f"echo '{conversation._id}' > /workspace/conversation_id.txt"
            )
            workspace.execute_command(
                f"echo '{agent.llm.model}' > /workspace/agent_model.txt"
            )
        except Exception as e:
            print(
                f"[runner] [{agent_name}] conversation info write failed: {e}",
                file=sys.stderr,
            )

        # --- Process initial trigger ---
        _write_status("running", f"processing {trigger.kind}")
        print(f"[runner] [{agent_name}] processing: {trigger.kind} #{trigger.number}")
        usage_path = Path(workspace_dir) / "usage.json"

        def _report_conversation_error(
            error: BaseException, traceback_text: str
        ) -> None:
            """Queue a conversation failure report for the coadvisor.

            Args:
                error: Conversation exception.
                traceback_text: Formatted exception traceback.
            """
            action_path = _notify_coadvisor_of_conversation_error(
                outbox=host_outbox,
                agent_name=agent_name,
                identity=identity,
                repo=repo,
                issue_number=issue_number,
                conversation_id=getattr(conversation, "_id", conversation_id),
                error=error,
                traceback_text=traceback_text,
            )
            if action_path is None:
                raise OSError("conversation error action was not written")

        health_dir = (
            Path(workspace_dir) / "agent_conversations" / conversation_id.hex
            if conversation_id is not None else None
        )
        turn_observation = _TurnObservation(
            Path(workspace_dir), health_dir, agent_name
        )
        conv_runner = _ConversationRunner(
            conversation,
            agent_name,
            on_error=(
                _report_conversation_error
                if agent_name not in {"coadvisor", "swe-agent"}
                else None
            ),
            on_complete=turn_observation.finish,
            runtime_budget_path=runtime_budget_path,
        )

        def _record_thread_completion(label: str) -> bool:
            """Record a finished turn and snapshot its token usage.

            Args:
                label: Label for the token usage snapshot.

            Returns:
                True if the conversation thread remains active.
            """
            if conv_runner.record_completion(_write_status, turn_observation.completion_detail):
                return True
            _log_token_usage(
                conversation,
                agent_name,
                label=label,
                usage_path=usage_path,
            )
            return False

        if agent_name == "coadvisor" and trigger.kind == "team_heartbeat":
            prompt += _refresh_coadvisor_heartbeat(
                workspace, f"/workspace/project/{repo_name}"
            )
        turn_observation.begin(trigger)
        try:
            while True:
                _wait_for_control(repo, issue_number, session_id)
                with control.lifecycle_lock(repo):
                    if control.read_control(repo).is_held(issue_number, session_id=session_id):
                        continue
                    conversation.send_message(prompt)
                    conv_runner.ensure_running("initial-trigger")
                    break
        except Exception as e:
            turn_observation.finish(e)
            _write_status("crashed", f"initial trigger failed: {e}")
            print(
                f"[runner] [{agent_name}] ERROR: conversation.run() failed on initial trigger "
                f"({trigger.kind}): {e}\n"
                f"  Common causes: stale Docker container on port {agent_port} "
                f"(run daemon with --clear-sessions), MCP server startup failure, "
                f"or LLM API error.\n"
                f"  Check: docker ps | grep agent-server",
                file=sys.stderr,
            )
            raise

        seen_trigger_keys: set[str] = set()
        if trigger.key != INIT_TRIGGER_KEY:
            seen_trigger_keys.add(trigger.key)

        # Ephemeral swe-agents are one-shot (route_to_swe_agent never reuses them):
        # the single delegated task — culminating in the PR it opens — IS the whole
        # session. So skip the inbox-watch loop entirely; fall through to
        # conversation.close() and let the `with DockerWorkspace(...)` block tear the
        # container down. reconcile_tmux then reaps the session when the pane exits.
        ephemeral = agent_name == "swe-agent"
        if ephemeral:
            print(
                f"[runner] [{agent_name}] ephemeral task complete — shutting down "
                f"(no inbox loop for swe-agents, waiting on Conversation to finish)"
            )
            held = False
            while conv_runner.is_alive or held:
                mode = control.read_control(repo).effective(issue_number, session_id=session_id)
                held = _apply_ephemeral_run_control(
                    mode, held, conv_runner, _write_status
                )
                conv_runner.check_exception()
                conv_runner.join(timeout=0.2)
                if held and not conv_runner.is_alive:
                    time.sleep(INBOX_OUTBOX_INTERVAL_S)
            _log_token_usage(
                conversation, agent_name, label="ephemeral task complete", usage_path=usage_path
            )
            _write_status("stopped", "swe-agent task complete; exiting")
        else:
            # --- Event loop: watch inbox + bridge outbox ---
            print(f"[runner] [{agent_name}] entering inbox watch loop")
        processed_files: set[str] = set()
        container_outbox = "/workspace/outbox"
        last_token_log_ts = time.time()
        # A one-shot swe-agent has already written its final `stopped`; recording
        # completion here would overwrite it with `idle`, and the daemon would then
        # read a clean exit as a crash.
        _last_thread_alive = (
            False
            if ephemeral
            else _record_thread_completion(label="initial trigger complete")
        )

        # `ephemeral` never changes inside, so this is `while True` for long-lived
        # agents (coadvisor/cosolver) and a no-op for one-shot swe-agents.
        held = False
        while not ephemeral:
            try:
                # --- Out-of-band run control (`sciencehands pause/resume`) ---
                # Read every pass so a hold applied from another terminal takes
                # effect within INBOX_OUTBOX_INTERVAL_S. conversation.pause() is
                # honored *between agent steps*, so the agent finishes the step
                # it is on rather than being cut off mid-tool-call.
                mode = control.read_control(repo).effective(issue_number, session_id=session_id)
                if mode is not control.RunMode.RUNNING and not held:
                    held = True
                    _write_status("pausing", f"pause requested by `sciencehands {mode.value}`")
                    conv_runner.request_pause()
                    print(
                        f"[runner] [{agent_name}] held ({mode.value}) — finishing "
                        f"current step, then waiting for resume"
                    )
                elif mode is control.RunMode.RUNNING and held and not conv_runner.pause_pending:
                    conv_runner.resume()
                    held = False
                    _write_status("running", "resumed")
                    print(f"[runner] [{agent_name}] resumed")
                    # Any messages queued before the pause are still on the
                    # conversation; restart the run thread so they get picked up.
                    _last_thread_alive = conv_runner.is_alive

                # Check before the held short-circuit so a turn that fails while
                # pausing still reports promptly instead of waiting for resume.
                conv_runner.check_exception()
                if held:
                    if not conv_runner.pause_pending:
                        _write_status("paused", f"held by `sciencehands {mode.value}`")
                    # Skip the whole pass: leave inbox triggers on disk and the
                    # container's outbox untouched, so nothing is consumed while
                    # the agent is not allowed to act on it. Both drain on resume.
                    time.sleep(INBOX_OUTBOX_INTERVAL_S)
                    continue

                try:
                    ls_result = workspace.execute_command(
                        f"find {container_outbox} -maxdepth 1 -type f -name '*.json' | sort"
                    )
                    if ls_result.exit_code:
                        raise RuntimeError(f"cannot list container outbox: {ls_result.stderr}")
                    for line in ls_result.stdout.splitlines():
                        fname = Path(line).name
                        if not fname.startswith("action_") or not fname.endswith(".json"):
                            continue
                        host_action = host_outbox / fname
                        archived = (
                            host_outbox / "processed" / fname,
                            host_outbox / "errors" / fname,
                        )
                        if not any(path.exists() for path in archived):
                            content_result = workspace.execute_command(
                                f"cat {shlex.quote(f'{container_outbox}/{fname}')}"
                            )
                            if content_result.exit_code:
                                raise RuntimeError(
                                    f"cannot read container outbox action {fname}: "
                                    f"{content_result.stderr}"
                                )
                            payload = json.loads(content_result.stdout)
                            if not isinstance(payload, dict):
                                raise ValueError(f"outbox action {fname} is not a JSON object")
                            with control.lifecycle_lock(repo):
                                current = control.read_control(repo)
                                if current.is_held(issue_number, session_id=session_id):
                                    break
                                if host_action.exists():
                                    if json.loads(host_action.read_text()) != payload:
                                        raise RuntimeError(
                                            f"host and container outbox disagree for {fname}"
                                        )
                                else:
                                    file_state.atomic_write(host_action, payload, mode=0o644)
                        remove_result = workspace.execute_command(
                            f"rm {shlex.quote(f'{container_outbox}/{fname}')}"
                        )
                        if remove_result.exit_code:
                            raise RuntimeError(
                                f"cannot remove bridged action {fname}: {remove_result.stderr}"
                            )
                        print(f"[runner] [{agent_name}] bridged outbox action: {fname}")
                except Exception as e:
                    print(
                        f"[runner] [{agent_name}] outbox bridge error: {e}",
                        file=sys.stderr,
                    )

                # --- Update status when thread transitions alive → dead ---
                _thread_alive = conv_runner.is_alive
                if _last_thread_alive and not _thread_alive:
                    _record_thread_completion(label="background turn complete")
                _last_thread_alive = _thread_alive

                # --- Check inbox for new triggers ---
                trigger_files = sorted(inbox_path.glob("trigger_*.json"))
                new_files = [f for f in trigger_files if f.name not in processed_files]
                if new_files:
                    # A key renewed on the host (e.g. a daily SSH certificate)
                    # reaches the container before the agent's next turn.
                    credential_stamp = _refresh_agent_credentials(
                        getattr(workspace, "_container_id", None),
                        credential_copies, credential_stamp, agent_name,
                    )

                # Patrick: Currently this loops over new files and processes them (calls the agent) sequentially, which is simpler and more robust.
                # In the future we could consider parallel processing if needed, but that would require more complex state management
                for tf in new_files:
                    try:
                        tdata = json.loads(tf.read_text())
                        new_trigger = trigger_from_dict(tdata)
                    except Exception as e:
                        print(
                            f"[runner] [{agent_name}] bad trigger file {tf}: {e}",
                            file=sys.stderr,
                        )
                        continue

                    if new_trigger.key in seen_trigger_keys:
                        print(
                            f"[runner] [{agent_name}] skipping duplicate inbox trigger key {new_trigger.key!r}"
                        )
                        _delete_inbox_trigger_file(tf, agent_name)
                        continue

                    print(
                        f"[runner] [{agent_name}] inbox trigger: {new_trigger.kind} #{new_trigger.number}"
                    )
                    _write_status("running", f"processing {new_trigger.kind}")

                    # Build follow-up message for the latest trigger
                    new_context = ""
                    if (
                        new_trigger.kind not in TEAM_TRIGGER_KINDS
                        and new_trigger.number is not None
                    ):
                        try:
                            # A separate GitHub API call is made to fetch the issue thread, using the provided token.
                            # If we need to reduce # of API calls, we can consider ignoring thread context or caching
                            # Fall back to the session token so a failed lookup
                            # doesn't silently drop the issue context.
                            maybe_fresh_token = load_github_token() or gh_token
                            new_thread = fetch_issue_thread(
                                owner, repo_name, new_trigger.number, maybe_fresh_token
                            )
                            new_context = format_issue_thread(new_thread, use_thread=False)
                        except Exception:
                            new_context = ""
                    followup = build_GitHub_IssuePR_message(
                        new_trigger, new_context, is_main_role=is_main_role
                    )

                    # Inject the message into the conversation. If the agent thread is
                    # still running (processing a prior turn), the message is queued and
                    # picked up without restarting run(). If the thread has stopped, a
                    # new one is started to process the queued message.
                    #
                    # Exception: the coadvisor and simulated research advisor do not support mid-turn injection —
                    # wait for the current turn to finish before delivering the next
                    # message so its conversation state is always fully settled.
                    if (agent_name == "coadvisor" or agent_name == "simulated_research_advisor") and conv_runner.is_alive:
                        print(
                            f"[runner] [{agent_name}] waiting for current turn to "
                            f"finish before injecting {new_trigger.kind}"
                        )
                        while conv_runner.is_alive and not control.read_control(repo).is_held(issue_number, session_id=session_id):
                            conv_runner.join(timeout=0.2)
                    if control.read_control(repo).is_held(issue_number, session_id=session_id):
                        break
                    if agent_name == "coadvisor" and new_trigger.kind == "team_heartbeat":
                        followup += _refresh_coadvisor_heartbeat(
                            workspace, f"/workspace/project/{repo_name}"
                        )
                    if not conv_runner.is_alive:
                        turn_observation.begin(new_trigger)
                    try:
                        if not conv_runner.deliver_trigger(
                            repo, issue_number, new_trigger, followup, seen_trigger_keys,
                            session_id=session_id,
                        ):
                            break
                    except Exception as send_error:
                        turn_observation.finish(send_error)
                        raise
                    _last_thread_alive = _record_thread_completion(label=f"{new_trigger.kind}-#{new_trigger.number} complete")

                    print(
                        f"[runner] [{agent_name}] inbox trigger injected: {new_trigger.kind}"
                    )
                    # only add to list of processed files
                    # after successfully injecting the trigger and ensuring the thread is running.
                    processed_files.add(tf.name)
                    _delete_inbox_trigger_file(tf, agent_name)


                # TODO: Remove dead code, or handle shutdown from runner properly:
                """
                runner event loop
                    -> writes close_session action to container outbox
                    -> runner bridges it to host outbox
                    -> daemon processes action
                    -> SessionManager.stop_session(session_id)
                    -> docker stop
                    -> tmux kill-session
                """
                if (inbox_path / "SHUTDOWN").exists():
                    print(f"[runner] [{agent_name}] shutdown sentinel found")
                    _write_status("stopped", "shutdown requested")
                    break

                # Periodic token-usage snapshot.
                if time.time() - last_token_log_ts >= TOKEN_USAGE_LOG_INTERVAL_S:
                    _thread_alive_now = conv_runner.is_alive
                    label = "in-progress" if _thread_alive_now else "periodic"
                    _log_token_usage(
                        conversation,
                        agent_name,
                        label=label,
                        usage_path=usage_path
                    )
                    last_token_log_ts = time.time()

                time.sleep(INBOX_OUTBOX_INTERVAL_S)

            except KeyboardInterrupt:
                _write_status("stopped", "interrupted")
                break
            except Exception as e:
                print(f"[runner] [{agent_name}] error: {e}", file=sys.stderr)
                tb = traceback.format_exc(limit=12)
                print(tb, file=sys.stderr)
                status = (
                    "pausing" if held and conv_runner.pause_pending else
                    "paused" if held else ("running" if conv_runner.is_alive else "idle")
                )
                _write_status(status, f"error: {e}\n{tb}")
                time.sleep(10)

        # Final token-usage snapshot after the main loop ends.
        # Catches any fast-completing agent turns that may have finished before the periodic snapshot.
        _log_token_usage(
            conversation,
            agent_name,
            label="final",
            usage_path=usage_path
        )
        try:
            conversation.close()
        except Exception:
            pass

    shutil.rmtree(host_tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------


def _default_workspace_dir(agent_name: str, repo: str) -> str:
    """Construct the default workspace path for a role and repository.

    Args:
        agent_name: Agent role.
        repo: GitHub repository in owner/name form.

    Returns:
        The host workspace path.
    """
    return str(paths.run_root() / f"sh_{agent_name}_{repo.replace('/', '__')}")


def main() -> None:
    """Parse runner CLI arguments and launch an agent session."""
    import argparse

    ap = argparse.ArgumentParser(description="ScienceHands agent runner")

    ap.add_argument("--repo", required=True, help="owner/repo")
    ap.add_argument(
        "--role",
        required=True,
        default="default",
        help="Agent role (e.g. coadvisor or cosolver)",
    )
    ap.add_argument(
        "--agent-role-config",
        default=None,
        help="Explicit role config YAML filename override under "
        "sciencehands/agents/config/<role>/. Normally omitted — resolved "
        "automatically from _active_team.json (cosolver) or default.yaml "
        "(coadvisor and everything else).",
    )
    ap.add_argument(
        "--execution-environment",
        default="default",
        help="Profile to select from the role config YAML",
    )
    ap.add_argument(
        "--trigger-json", default=None, help="Initial trigger as JSON string"
    )
    ap.add_argument(
        "--trigger-file", default=None, help="Path to JSON file with initial trigger"
    )
    ap.add_argument("--workspace-dir", default=None)
    ap.add_argument("--inbox-dir", default=None)
    # ap.add_argument(
    #     "--post-final-response", action="store_true", default=False,
    #     help="Runner posts the agent's final response as a GitHub comment. "
    #          "When disabled (default), the agent posts via its own MCP tools.",
    # )
    ap.add_argument(
        "--is-main-role",
        action="store_true",
        default=False,
        help="Whether this agent is the main role (e.g. coadvisor). "
        " If True, prompts will instruct the agent to post final responses to GitHub.",
    )
    ap.add_argument(
        "--identity",
        default=None,
        help="Team Identity this instance embodies, e.g. "
        "'OrganicChemistryLiteratureAgent'. Used to sign GitHub comments.",
    )
    ap.add_argument(
        "--identity-class",
        default=None,
        help="Capability template (Role) the Identity is built from, e.g. "
        "'literature_agent'. Selects the specialization prompt/skills.",
    )
    ap.add_argument(
        "--issue-number",
        type=int,
        default=None,
        help="Issue this cosolver serves. Only used to resolve per-issue run "
        "control (`sciencehands pause --issue N`); absent for repo-scoped roles.",
    )

    args = ap.parse_args()
    agent_name = args.role

    # Host-side (e.g., disk) location where state/logging is stored
    # outside of DockerWorkspace
    ws_dir = args.workspace_dir or _default_workspace_dir(agent_name, args.repo)
    inbox = args.inbox_dir or os.path.join(ws_dir, "inbox")

    # Held until this process exits, so the daemon can tell a dead runner from a
    # live one even when it dies without writing status.json.
    os.makedirs(ws_dir, exist_ok=True)
    try:
        with control.lifecycle_lock(args.repo):
            runner_lock.hold(ws_dir)
    except OSError as e:
        print(f"[runner] could not take {runner_lock.LOCK_NAME}: {e}", file=sys.stderr)
        raise

    initial_trigger = None
    if args.trigger_file:
        with open(args.trigger_file) as f:
            initial_trigger = trigger_from_dict(json.load(f))
    elif args.trigger_json:
        initial_trigger = trigger_from_dict(json.loads(args.trigger_json))

    print(
        f"[runner] starting {agent_name} for {args.repo} (is_main_role={args.is_main_role})"
    )
    run_agent_session(
        agent_name=agent_name,
        repo=args.repo,
        agent_role_config=args.agent_role_config,
        execution_environment=args.execution_environment,
        initial_trigger=initial_trigger,
        workspace_dir=ws_dir,
        inbox_dir=inbox,
        is_main_role=args.is_main_role,
        identity=args.identity,
        identity_class=args.identity_class,
        issue_number=args.issue_number,
    )


if __name__ == "__main__":
    print("PROJECT_ROOT:", PROJECT_ROOT)
    main()
