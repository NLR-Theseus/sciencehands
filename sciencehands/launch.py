"""``sciencehands start``: check the host, then run the daemon in this terminal.

Replaces ``scripts/run_app.sh``. Settings arrive fully resolved (see
``sciencehands.settings``); this module owns only what the script did besides
exporting variables — the tmux/Docker checks, the optional simulated research
advisor daemon beside the main one, and shutting that down when the main one exits.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence

from sciencehands import settings

APP_SCRIPT = Path(__file__).resolve().parent / "app" / "app.py"
ADVISOR_ROLE = "simulated_research_advisor"
ADVISOR_ROLE_CONFIG_DEFAULT = "level1_auto_approve.yaml"
ADVISOR_LOG = "~/.sciencehands_simulated_research_advisor.log"
RATE_LIMIT_SETTING = "SCIENCEHANDS_TRIGGER_RATE_LIMIT"
ADVISOR_LOG_ENV = "SCIENCEHANDS_ADVISOR_LOG"

#: Filled in by --enable-otel when not already set. The endpoint has no default: it
#: is a LAN address of the machine running the collector, different for everyone.
OTEL_DEFAULTS = {
    "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "http/protobuf",
    "OTEL_SERVICE_NAME": "openhands",
}


def preflight(secrets_file: Optional[Path] = None) -> List[str]:
    """Host problems that would make the daemon fail on its first session."""
    problems = []
    # base_runner copies this into every agent container unconditionally, so a missing
    # one is not a degraded run — it is a FileNotFoundError on the first session, long
    # after `start` said everything was fine.
    secrets = secrets_file if secrets_file is not None else settings.secrets_env_file()
    if not secrets.is_file():
        problems.append(
            f"{secrets} is missing; every agent container mounts it, so the first agent "
            "would crash. Run `sciencehands init` to write it."
        )
    if shutil.which("tmux") is None:
        problems.append("tmux is required but not installed.")
    if shutil.which("docker") is None:
        problems.append("docker is not installed (or not on PATH).")
        return problems
    try:
        ok = subprocess.run(
            ["docker", "info"], capture_output=True, timeout=30
        ).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        ok = False
    if not ok:
        problems.append("Docker is not running. Start Docker and try again.")
    return problems


def daemon_command(daemon_args: Sequence[str]) -> List[str]:
    return [sys.executable, str(APP_SCRIPT), *daemon_args]


def advisor_command(daemon_args: Sequence[str], role_config: str) -> List[str]:
    args = iter(daemon_args)
    advisor_args = []
    for arg in args:
        if arg == "--state":
            value = next(args, None)
            if value is None or value.startswith("--"):
                raise ValueError("--state requires a path")
        elif not arg.startswith("--state="):
            advisor_args.append(arg)
    return daemon_command(advisor_args) + [
        "--agent-role", ADVISOR_ROLE,
        "--agent-role-config", role_config,
        "--tag", "alex",
    ]


def with_venv(env: Dict[str, str]) -> Dict[str, str]:
    """Make sure runners find this venv even if it was never `activate`d.

    Each runner's launch.sh re-activates ``$VIRTUAL_ENV``; without it the runner's
    bare ``python`` is whatever is first on PATH. Calling ``.venv/bin/sciencehands``
    directly would otherwise launch a daemon whose agents cannot import anything.
    """
    if not env.get("VIRTUAL_ENV") and sys.prefix != sys.base_prefix:
        env = {**env, "VIRTUAL_ENV": sys.prefix}
    return env


def _exit_code(rc: int) -> int:
    return rc if rc >= 0 else 128 - rc


def _wait(proc: subprocess.Popen) -> int:
    """Wait out the daemon. Ctrl-C reaches it directly (same process group), so
    the first one is left to its own shutdown; a second terminates, a third kills."""
    interrupts = 0
    while True:
        try:
            return _exit_code(proc.wait())
        except KeyboardInterrupt:
            interrupts += 1
            if interrupts == 2:
                proc.terminate()
            elif interrupts >= 3:
                proc.kill()


def run(
    env: Dict[str, str],
    daemon_args: Sequence[str],
    *,
    with_advisor: bool = False,
    advisor_role_config: str = ADVISOR_ROLE_CONFIG_DEFAULT,
    popen: Callable[..., subprocess.Popen] = subprocess.Popen,
    log: Callable[[str], None] = print,
) -> int:
    advisor: Optional[subprocess.Popen] = None
    daemon: Optional[subprocess.Popen] = None
    advisor_log = None

    def _on_sigterm(signum, frame):
        for proc in (daemon, advisor):
            if proc is not None and proc.poll() is None:
                proc.terminate()

    previous = signal.signal(signal.SIGTERM, _on_sigterm)
    try:
        if with_advisor:
            log_path = Path(os.getenv(ADVISOR_LOG_ENV, ADVISOR_LOG)).expanduser()
            log_path.parent.mkdir(parents=True, exist_ok=True)
            advisor_log = open(log_path, "wb")
            # Its own session, so the terminal's Ctrl-C goes to the main daemon
            # only; the advisor is stopped once, below, after the main one exits.
            advisor_env = {key: value for key, value in env.items() if key != "STATE_PATH"}
            advisor = popen(
                advisor_command(daemon_args, advisor_role_config),
                env=advisor_env,
                stdout=advisor_log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            log(f"[sciencehands start] {ADVISOR_ROLE} daemon PID {advisor.pid} (log: {log_path})")
            # The advisor's comments are this daemon's triggers, in bursts by design;
            # the per-user rate limit would stall the loop. (The advisor daemon
            # turns its own limit off.)
            env = {**env, RATE_LIMIT_SETTING: "0"}
        daemon = popen(daemon_command(daemon_args), env=env)
        return _wait(daemon)
    finally:
        signal.signal(signal.SIGTERM, previous)
        if advisor is not None and advisor.poll() is None:
            log(f"[sciencehands start] stopping {ADVISOR_ROLE} daemon (PID {advisor.pid})")
            advisor.terminate()
            try:
                advisor.wait(timeout=15)
            except subprocess.TimeoutExpired:
                advisor.kill()
        if advisor_log is not None:
            advisor_log.close()
