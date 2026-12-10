from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import sys
import time
from urllib.parse import urlsplit
import uuid
from typing import TextIO
import json

import pytest


ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "sciencehands" / "app" / "base_runner.py"
DEFAULT_DOCKER_LLM_BASE_URL = "http://host.docker.internal:4000/v1"
# Dedicated private sandbox repos + open test issue for live GitHub integration
# tests. Override via SCIENCEHANDS_LIVE_GH_REPO / SCIENCEHANDS_LIVE_GH_ISSUE /
# SCIENCEHANDS_LIVE_RESET_REPO / SCIENCEHANDS_LIVE_GH_SECOND_REPO. Contributors
# outside NLR-Theseus without access to these private repos skip cleanly.
DEFAULT_LIVE_GH_REPO = "NLR-Theseus/sciencehands-github-integration-tests"
DEFAULT_LIVE_GH_DESTRUCTIVE_REPO = (
    "NLR-Theseus/sciencehands-github-integration-tests-destructive"
)
DEFAULT_LIVE_GH_ISSUE = "70"
_PRIVATE_DEFAULT_REPOS = {DEFAULT_LIVE_GH_REPO, DEFAULT_LIVE_GH_DESTRUCTIVE_REPO}
_LIVE_REPO_DEFAULTS = {
    "SCIENCEHANDS_LIVE_GH_REPO": DEFAULT_LIVE_GH_REPO,
    "SCIENCEHANDS_LIVE_RESET_REPO": DEFAULT_LIVE_GH_DESTRUCTIVE_REPO,
    "SCIENCEHANDS_LIVE_GH_SECOND_REPO": DEFAULT_LIVE_GH_DESTRUCTIVE_REPO,
    "REPO": DEFAULT_LIVE_GH_REPO,
}
_REPO_ACCESS_CACHE: dict[str, bool] = {}
_DEFAULTED_LIVE_ENV_KEYS: list[str] = []


def restore_defaulted_live_env() -> None:
    """Undo any live-test env defaults applied by require_live_environment."""
    while _DEFAULTED_LIVE_ENV_KEYS:
        os.environ.pop(_DEFAULTED_LIVE_ENV_KEYS.pop(), None)


def ensure_live_repo_accessible(repo: str) -> None:
    """Skip cleanly when a default private NLR-Theseus sandbox repo is unreachable."""
    if repo not in _PRIVATE_DEFAULT_REPOS:
        return
    accessible = _REPO_ACCESS_CACHE.get(repo)
    if accessible is None:
        import requests
        from sciencehands import github_host as ghhost

        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        if not token:
            accessible = False
        else:
            try:
                resp = requests.get(
                    f"{ghhost.api_base()}/repos/{repo}",
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Accept": "application/vnd.github+json",
                    },
                    timeout=15,
                )
                accessible = resp.status_code == 200
            except requests.RequestException:
                accessible = False
        _REPO_ACCESS_CACHE[repo] = accessible
    if not accessible:
        pytest.skip(
            f"No access to private default test repo {repo}; set "
            "SCIENCEHANDS_LIVE_GH_REPO / SCIENCEHANDS_LIVE_RESET_REPO to your own test repo"
        )


def validate_llm_base_url(value: str) -> str:
    """Validate and normalize a LiteLLM HTTP(S) base URL reachable from Docker."""
    try:
        parsed = urlsplit(value)
        valid = parsed.scheme in {"http", "https"} and parsed.hostname and (
            parsed.port is None or parsed.port > 0
        )
    except ValueError as exc:
        raise ValueError(f"Invalid LiteLLM URL: {exc}") from exc
    if not valid:
        raise ValueError("LiteLLM URL must be an absolute HTTP(S) URL")
    return value.rstrip("/")


def configured_llm_base_url(
    environ: Mapping[str, str] | None = None,
    *,
    override_var: str | None = None,
    default: str = DEFAULT_DOCKER_LLM_BASE_URL,
) -> str:
    env = os.environ if environ is None else environ
    raw = (env.get(override_var) if override_var else None) or env.get("LLM_BASE_URL") or default
    return validate_llm_base_url(raw)


@contextmanager
def temporary_environment(**values: str | None):
    previous = {key: os.environ.get(key) for key in values}
    for key, value in values.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


@contextmanager
def without_active_team_overlay():
    """Temporarily hide sciencehands/_active_team.json so default.yaml is used."""
    active_team = ROOT / "sciencehands" / "_active_team.json"
    saved = active_team.read_bytes() if active_team.is_file() else None
    if saved is not None:
        active_team.unlink(missing_ok=True)
    try:
        yield
    finally:
        if saved is not None:
            active_team.write_bytes(saved)


def require_live_environment(
    names: tuple[str, ...], *, executables: tuple[str, ...] = ("docker", "tmux")
) -> None:
    resolved_defaults: dict[str, str] = {}
    for name in names:
        if name in _LIVE_REPO_DEFAULTS and not os.environ.get(name):
            resolved_defaults[name] = _LIVE_REPO_DEFAULTS[name]
    if "SCIENCEHANDS_LIVE_GH_ISSUE" in names and not os.environ.get("SCIENCEHANDS_LIVE_GH_ISSUE"):
        effective_repo = (
            os.environ.get("SCIENCEHANDS_LIVE_GH_REPO")
            or resolved_defaults.get("SCIENCEHANDS_LIVE_GH_REPO")
        )
        if effective_repo == DEFAULT_LIVE_GH_REPO:
            resolved_defaults["SCIENCEHANDS_LIVE_GH_ISSUE"] = DEFAULT_LIVE_GH_ISSUE

    missing = [
        name for name in names
        if not os.environ.get(name) and name not in resolved_defaults
    ]
    if missing:
        pytest.skip("Live test requires: " + ", ".join(missing))

    for name in names:
        if name in _LIVE_REPO_DEFAULTS:
            repo = os.environ.get(name) or resolved_defaults.get(name, "")
            if repo in _PRIVATE_DEFAULT_REPOS:
                ensure_live_repo_accessible(repo)

    for name, value in resolved_defaults.items():
        os.environ[name] = value
        _DEFAULTED_LIVE_ENV_KEYS.append(name)

    for executable in executables:
        assert shutil.which(executable), f"{executable} is required"
    if "docker" in executables:
        subprocess.run(["docker", "info"], check=True, capture_output=True, timeout=30)


def isolate_live_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    deployment = tmp_path / "deployment"
    deployment.mkdir()
    (deployment / "secrets.env").touch(mode=0o600)
    auth_dir = tmp_path / "auth"
    auth_dir.mkdir()
    for name, value in {
        "SCIENCEHANDS_RUN_ROOT": str(tmp_path / "runs"),
        "SCIENCEHANDS_HOME": str(deployment),
        "SCIENCEHANDS_CONTROL_DIR": str(tmp_path / "control"),
        "SCIENCEHANDS_SESSION_REGISTRY": str(tmp_path / "sessions.json"),
        "SCIENCEHANDS_AUTH_DIR": str(auth_dir),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "SCIENCEHANDS_PERSIST_CONVERSATIONS": "1",
        "VIRTUAL_ENV": sys.prefix,
        "PYTHONPATH": str(ROOT),
        "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"],
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("SCIENCEHANDS_TEAM", raising=False)


def leftover_resources(tmp_path: Path) -> list[str]:
    """Test-owned runners, tmux sessions, and containers still present."""
    from sciencehands.app import runner_lock
    from sciencehands.app.session_manager import sanitize_tmux_name

    leftovers = [f"container {cid[:12]}" for cid in sorted(containers_mounting(tmp_path))]
    runs = tmp_path / "runs"
    workspaces = [p for p in runs.iterdir() if p.is_dir()] if runs.is_dir() else []
    tmux_names: set[str] = set()
    if shutil.which("tmux"):
        tmux = subprocess.run(
            ["tmux", "list-sessions", "-F", "#{session_name}"],
            capture_output=True, text=True, timeout=30,
        )
        if tmux.returncode == 0:
            tmux_names = set(tmux.stdout.split())
    for workspace in workspaces:
        if runner_lock.runner_alive(workspace):
            leftovers.append(f"runner {workspace.name}")
        if sanitize_tmux_name(workspace.name) in tmux_names:
            leftovers.append(f"tmux {workspace.name}")
    return leftovers


def restore_tmp_path_ownership(tmp_path: Path, *, image: str | None = None) -> None:
    """Final cleanup: verify nothing test-owned survived, then reclaim the tree.

    A cleanup attempt is not proof of cleanup, so leftovers fail the test.
    """
    leftovers = leftover_resources(tmp_path) if shutil.which("docker") else []
    _restore_ownership(tmp_path, image=image)
    if leftovers:
        raise AssertionError("Live test left resources behind: " + ", ".join(leftovers))


def _restore_ownership(tmp_path: Path, *, image: str | None = None) -> None:
    target_image = image or os.environ["SCIENCEHANDS_AGENT_SERVER_IMAGE"]
    subprocess.run(
        [
            "docker", "run", "--rm", "--network", "none", "--user", "0:0",
            "--volume", f"{tmp_path}:/test-root", "--entrypoint", "/bin/sh",
            target_image,
            "-c", 'chown -hR "$1:$2" /test-root', "cleanup",
            str(os.getuid()), str(os.getgid()),
        ],
        check=True, capture_output=True, text=True, timeout=30,
    )
    for path in (tmp_path, *tmp_path.rglob("*")):
        owner = path.lstat()
        if (owner.st_uid, owner.st_gid) != (os.getuid(), os.getgid()):
            raise RuntimeError(f"Container-owned path remains in test temp tree: {path}")


def run_cli(repo: str, *args: str) -> subprocess.CompletedProcess[str]:
    result = run_cli_result(repo, *args)
    assert result.returncode == 0, (
        f"sciencehands {args[0]} failed ({result.returncode}):\n"
        f"{result.stdout}\n{result.stderr}"
    )
    return result


def run_cli_result(repo: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "sciencehands.cli", args[0], "--repo", repo, *args[1:]],
        cwd=ROOT, capture_output=True, text=True, timeout=60,
    )


def wait_for_process_output(
    process: subprocess.Popen[bytes], expected: bytes, *, timeout: float = 30,
    output_fd: int | None = None,
) -> bytes:
    if output_fd is None:
        if process.stdout is None:
            raise ValueError("process stdout must be captured")
        output_fd = process.stdout.fileno()
    output = bytearray()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        readable, _, _ = select.select([output_fd], [], [], min(0.2, deadline - time.monotonic()))
        if readable:
            chunk = os.read(output_fd, 4096)
            if chunk:
                output.extend(chunk)
                if expected in output:
                    return bytes(output)
        if process.poll() is not None and not readable:
            break
    raise AssertionError(
        f"Timed out waiting for process output {expected!r}; "
        f"exit={process.poll()} output={bytes(output).decode(errors='replace')}"
    )


def container_name(container_id: str) -> str:
    result = subprocess.run(
        ["docker", "inspect", "--format", "{{.Name}}", container_id],
        check=True, capture_output=True, text=True, timeout=30,
    )
    return result.stdout.strip().removeprefix("/")


def container_is_running(container_id: str) -> bool:
    result = subprocess.run(
        ["docker", "ps", "-q", "--no-trunc", "--filter", f"id={container_id}"],
        check=True, capture_output=True, text=True, timeout=30,
    )
    return bool(result.stdout.strip())


def container_runs(container_id: str, needle: str) -> bool:
    """Whether any process inside the test-owned container has ``needle`` in its argv."""
    result = subprocess.run(
        [
            "docker", "exec", container_id, "sh", "-c",
            "for f in /proc/[0-9]*/cmdline; do tr '\\0' ' ' < \"$f\"; echo; done",
        ],
        capture_output=True, text=True, timeout=30,
    )
    return needle in result.stdout


def containers_mounting(path: Path) -> set[str]:
    """IDs of running containers bind-mounting ``path`` or anything beneath it.

    Independent of the product's container attribution, so tests can count a
    session's containers without trusting the code under test.
    """
    ids = subprocess.run(
        ["docker", "ps", "-q", "--no-trunc"],
        check=True, capture_output=True, text=True, timeout=30,
    ).stdout.split()
    if not ids:
        return set()
    result = subprocess.run(
        ["docker", "inspect", "--format",
         "{{.Id}}{{range .Mounts}} {{.Source}}{{end}}", *ids],
        capture_output=True, text=True, timeout=30,
    )
    root = str(path.resolve())
    owned = set()
    for line in result.stdout.splitlines():
        container_id, *sources = line.split()
        if any(s == root or s.startswith(root + os.sep) for s in sources):
            owned.add(container_id)
    return owned


def wait_until(predicate, description: str, *, timeout: float = 30) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.2)
    raise AssertionError(f"Timed out waiting for {description}")


def lifecycle_lock_path(repo: str) -> Path:
    """The file ``control.lifecycle_lock(repo)`` flocks; kept in sync with control.py."""
    import hashlib

    from sciencehands import paths
    from sciencehands.app import control

    identity = f"{os.getenv('GH_HOST', 'github.com')}:{repo}:{paths.run_root().resolve()}"
    name = hashlib.sha256(identity.encode()).hexdigest()
    path = control.control_dir() / "locks" / f"{name}.lifecycle"
    with control.lifecycle_lock(repo):
        assert path.exists(), f"lifecycle lock moved; update lifecycle_lock_path ({path})"
    return path


def flock_waiters(lock_path: Path) -> set[int]:
    """PIDs currently waiting on ``lock_path`` (Linux ``/proc/locks``, macOS ``lsof``)."""
    proc_locks = Path("/proc/locks")
    if proc_locks.is_file():
        inode = lock_path.stat().st_ino
        waiters: set[int] = set()
        for line in proc_locks.read_text().splitlines():
            fields = line.split()
            if "->" not in fields or "FLOCK" not in fields:
                continue
            for index, field in enumerate(fields):
                parts = field.split(":")
                if len(parts) == 3 and parts[2].isdigit() and int(parts[2]) == inode:
                    waiters.add(int(fields[index - 1]))
        return waiters

    # macOS/BSD have no /proc/locks: any other process holding the lock file open
    # while the test holds the exclusive flock has reached the lock acquisition path.
    result = subprocess.run(
        ["lsof", "-t", str(lock_path)],
        capture_output=True, text=True, check=False, timeout=10,
    )
    self_pid = os.getpid()
    return {
        int(line)
        for line in result.stdout.splitlines()
        if line.strip().isdigit() and int(line) != self_pid
    }


def wait_for_flock_waiters(lock_path: Path, pids: set[int], *, timeout: float = 30) -> None:
    """Barrier: return once every process in ``pids`` is blocked on ``lock_path``."""
    wait_until(
        lambda: pids <= flock_waiters(lock_path),
        f"processes {sorted(pids)} blocked on {lock_path}",
        timeout=timeout,
    )


def runner_log_tail(workspace: Path) -> str:
    log_path = workspace / "runner.log"
    if not log_path.is_file():
        return "<no runner.log>"
    log_tail = "\n".join(log_path.read_text(errors="replace").splitlines()[-40:])
    for name in ("GH_TOKEN", "LLM_API_KEY"):
        secret = os.environ.get(name)
        if secret:
            log_tail = log_tail.replace(secret, "<redacted>")
    return log_tail


@dataclass
class LiveDaemon:
    process: subprocess.Popen[bytes]
    log_path: Path
    log_file: TextIO

    @classmethod
    def launch(
        cls, tmp_path: Path, repo: str, *, role: str = "coadvisor",
        extra_args: tuple[str, ...] = (), extra_env: dict[str, str] | None = None,
    ) -> "LiveDaemon":
        log_path = tmp_path / f"daemon-{role}-{uuid.uuid4().hex}.log"
        log_file = log_path.open("w")
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["DRY_RUN"] = "0"
        env.pop("SCIENCEHANDS_HUMAN_ADVISOR_AUTO_LABEL", None)
        env.update(extra_env or {})
        command = [
            sys.executable, "-m", "sciencehands.app.app",
            "--repo", repo,
            "--interval", "1",
            "--state", str(tmp_path / f"daemon-{role}-{uuid.uuid4().hex}.json"),
            "--session-registry", env["SCIENCEHANDS_SESSION_REGISTRY"],
            "--runner-script", str(RUNNER),
            "--agent-role", role,
            "--tag", f"sciencehands-live-disabled-{uuid.uuid4().hex}",
            "--mention", f"@sciencehands-live-disabled-{uuid.uuid4().hex}",
            *extra_args,
        ]
        process = subprocess.Popen(
            command, cwd=ROOT, env=env, stdout=log_file, stderr=subprocess.STDOUT,
        )
        return cls(process=process, log_path=log_path, log_file=log_file)

    @classmethod
    def launch_from_cli(
        cls, tmp_path: Path, repo: str, *, keep_hold: bool,
        extra_args: tuple[str, ...] = (), extra_env: dict[str, str] | None = None,
    ) -> "LiveDaemon":
        log_path = tmp_path / f"daemon-cli-{uuid.uuid4().hex}.log"
        log_file = log_path.open("w")
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["DRY_RUN"] = "0"
        env.pop("SCIENCEHANDS_HUMAN_ADVISOR_AUTO_LABEL", None)
        env.update(extra_env or {})
        command = [
            sys.executable, "-m", "sciencehands.cli", "start",
            *(("--keep-hold",) if keep_hold else ()),
            "--repo", repo,
            "--interval", "1",
            "--state", str(tmp_path / f"daemon-cli-{uuid.uuid4().hex}.json"),
            "--session-registry", env["SCIENCEHANDS_SESSION_REGISTRY"],
            "--runner-script", str(RUNNER),
            "--agent-role", "coadvisor",
            "--tag", f"sciencehands-live-disabled-{uuid.uuid4().hex}",
            "--mention", f"@sciencehands-live-disabled-{uuid.uuid4().hex}",
            *extra_args,
        ]
        process = subprocess.Popen(
            command, cwd=ROOT, env=env, stdout=log_file, stderr=subprocess.STDOUT,
        )
        return cls(process=process, log_path=log_path, log_file=log_file)

    def log(self) -> str:
        self.log_file.flush()
        return self.log_path.read_text(errors="replace")

    def wait_started(self, *, timeout: float = 120) -> None:
        def ready() -> bool:
            if self.process.poll() is not None:
                raise AssertionError(
                    f"Daemon exited with {self.process.returncode}; inspect {self.log_path}"
                )
            return "ScienceHands multi-agent daemon started" in self.log()

        wait_until(ready, "live daemon startup", timeout=timeout)

    def wait_cycles(self, count: int = 3, *, timeout: float = 90) -> None:
        """Wait for ``count`` further complete poll cycles to start after now.

        Waiting for full cycles — not a sleep — is what makes "the daemon did
        not launch X" meaningful after a control change.
        """
        start = self.log().count("polling…")

        def advanced() -> bool:
            if self.process.poll() is not None:
                raise AssertionError(
                    f"Daemon exited with {self.process.returncode}; inspect {self.log_path}"
                )
            return self.log().count("polling…") >= start + count

        wait_until(advanced, f"{count} daemon poll cycles", timeout=timeout)

    def stop(self) -> None:
        if self.process.poll() is None:
            self.process.send_signal(signal.SIGINT)
            try:
                self.process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                self.process.terminate()
                try:
                    self.process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=10)
        self.log_file.close()


def stop_registered_sessions(tmp_path: Path, repo: str) -> None:
    """Cleanup: stop every session this run's isolated registry knows for ``repo``."""
    from sciencehands.app.session_manager import SessionManager, SessionRegistry

    registry = SessionRegistry()
    manager = SessionManager(registry=registry, max_cosolvers=1)
    for sid, session in list(registry.sessions.items()):
        if session.repo == repo:
            manager.stop_session(sid)
        (tmp_path / "runs" / sid / "launch.sh").unlink(missing_ok=True)


def wait_for_prompt(workspace: Path, epoch: int, expected: str) -> str:
    from sciencehands.app import conversation_state, runner_lock

    deadline = time.monotonic() + int(os.getenv("SCIENCEHANDS_E2E_TIMEOUT", "300"))
    root = workspace / conversation_state.CONVERSATIONS_DIRNAME
    seen_running = False
    expected_id = uuid.uuid5(
        uuid.NAMESPACE_URL, conversation_state.conversation_key(workspace.name, epoch)
    ).hex
    while time.monotonic() < deadline:
        events = root / expected_id / "events"
        prompt_seen = any(
            expected in event.read_text(errors="replace")
            for event in events.glob("*.json")
        )
        status_path = workspace / "status.json"
        if status_path.exists():
            status = json.loads(status_path.read_text())
            assert status.get("status") != "crashed", (
                f"Runner crashed: {status}; inspect {workspace / 'runner.log'}"
            )
        alive = runner_lock.runner_alive(workspace)
        if alive:
            seen_running = True
        if (workspace / "runner.exit").exists():
            pytest.fail(
                f"Runner exited before the prompt was persisted; inspect {workspace / 'runner.log'}"
            )
        if seen_running and alive is False:
            pytest.fail(
                f"Runner exited before the prompt was persisted; inspect {workspace / 'runner.log'}"
            )
        if prompt_seen and seen_running:
            return expected_id
        time.sleep(0.5)
    pytest.fail(f"Timed out waiting for epoch {epoch} prompt; inspect {workspace / 'runner.log'}")


def wait_for_progress(workspace: Path, conversation_id: str) -> None:
    from sciencehands.app import runner_lock
    from sciencehands.app.conversation_health import read_health

    deadline = time.monotonic() + int(os.getenv("SCIENCEHANDS_E2E_TIMEOUT", "300"))
    conv_dir = workspace / "agent_conversations" / conversation_id
    while time.monotonic() < deadline:
        health = read_health(conv_dir)
        assert health.execution_status not in {"error", "stuck"}, health.detail
        if health.observed_steps or health.agent_responses:
            return
        if runner_lock.runner_alive(workspace) is False:
            exit_path = workspace / "runner.exit"
            exit_code = exit_path.read_text().strip() if exit_path.exists() else "unknown"
            pytest.fail(
                f"Runner exited with code {exit_code} before making progress; "
                f"last runner.log lines:\n{runner_log_tail(workspace)}"
            )
        time.sleep(0.5)
    pytest.fail(
        f"Timed out waiting for agent progress; last runner.log lines:\n"
        f"{runner_log_tail(workspace)}"
    )


def wait_for_runner_status(workspace: Path, expected: str) -> dict:
    status_path = workspace / "status.json"
    latest: dict = {}

    def matches() -> bool:
        nonlocal latest
        if status_path.exists():
            latest = json.loads(status_path.read_text())
            if latest.get("status") == "crashed" and expected != "crashed":
                pytest.fail(f"Runner crashed: {latest}; inspect {workspace / 'runner.log'}")
            return latest.get("status") == expected
        return False

    wait_until(matches, f"runner status {expected}", timeout=60)
    return latest


