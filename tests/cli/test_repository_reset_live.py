"""L11/L12: destructive repository-reset lifecycle checks; always require explicit opt-in."""

from __future__ import annotations

import base64
from contextlib import ExitStack
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import uuid

import pytest

from sciencehands.app import control, conversation_state, runner_lock
from sciencehands.app.app import _build_runner_command
from sciencehands.app.data_models import AgentRole, AgentSession, SessionStatus, Trigger
from sciencehands.app.reset_repo import survey
from sciencehands.app.session_manager import (
    SessionManager,
    SessionRegistry,
    _make_cosolver_session_id,
    sanitize_tmux_name,
    tmux_session_exists,
    trigger_to_dict,
)
from tests.live_support import (
    RUNNER,
    LiveDaemon,
    containers_mounting,
    isolate_live_runtime,
    require_live_environment,
    restore_tmp_path_ownership,
    run_cli_result,
    stop_registered_sessions,
    wait_for_prompt,
    wait_until,
)


pytestmark = [
    pytest.mark.integration,
    pytest.mark.docker,
    pytest.mark.network,
    pytest.mark.slow,
]

LIVE_AGENT_ENV = (
    "SCIENCEHANDS_AGENT_SERVER_IMAGE",
    "LLM_MODEL",
    "LLM_API_KEY",
    "LLM_BASE_URL",
)
REPO_ROOT = Path(__file__).resolve().parents[2]


def _target_repo() -> str:
    if os.getenv("SCIENCEHANDS_LIVE_ALLOW_REPO_RESET") != "YES":
        pytest.skip(
            "Set SCIENCEHANDS_LIVE_ALLOW_REPO_RESET=YES and designate "
            "SCIENCEHANDS_LIVE_RESET_REPO before running destructive reset scenarios"
        )
    require_live_environment(
        ("SCIENCEHANDS_LIVE_RESET_REPO", "GH_TOKEN"),
        executables=("docker", "tmux", "gh"),
    )
    repo = os.environ["SCIENCEHANDS_LIVE_RESET_REPO"]
    if repo.lower() == os.getenv("SCIENCEHANDS_LIVE_GH_REPO", "").lower():
        pytest.fail("The reset target must be separate from the ordinary live-test repository")
    if repo.count("/") != 1 or not all(repo.split("/")):
        pytest.fail("SCIENCEHANDS_LIVE_RESET_REPO must be OWNER/REPO")
    result = survey(repo)
    if result.can_force_push is not True:
        pytest.skip("The designated reset repository must allow force-pushing its default branch")
    return repo


def _gh(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["gh", *args], check=check, capture_output=True, text=True, timeout=60,
    )


def _repo_head(repo: str) -> tuple[str, str]:
    branch = _gh(
        "repo", "view", repo, "--json", "defaultBranchRef", "--jq", ".defaultBranchRef.name",
    ).stdout.strip()
    sha = _gh("api", f"repos/{repo}/commits/{branch}", "--jq", ".sha").stdout.strip()
    return branch, sha


def _seed_github(repo: str) -> dict:
    """Identifiable remote content the reset must remove."""
    token = uuid.uuid4().hex
    branch, sha = _repo_head(repo)
    path = f"sciencehands-live-seed-{token}.txt"
    _gh(
        "api", "-X", "PUT", f"repos/{repo}/contents/{path}",
        "-f", f"message=live reset seed {token}",
        "-f", f"content={base64.b64encode(token.encode()).decode()}",
        "-f", f"branch={branch}",
    )
    seed_branch = f"live-seed-{token}"
    _gh(
        "api", "-X", "POST", f"repos/{repo}/git/refs",
        "-f", f"ref=refs/heads/{seed_branch}", "-f", f"sha={sha}",
    )
    issue_url = _gh(
        "issue", "create", "--repo", repo,
        "--title", f"[live-test] reset seed {token}", "--body", "Removed by reset-repo.",
    ).stdout.strip()
    return {"path": path, "branch": seed_branch, "issue": int(issue_url.rsplit("/", 1)[1])}


def _reset_env(fault_dir: Path | None = None, extra_env: dict[str, str] | None = None) -> dict:
    env = os.environ.copy()
    env.pop("SCIENCEHANDS_GH_APP_CLIENT_ID", None)
    env.pop("SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH", None)
    if fault_dir is not None:
        env["PYTHONPATH"] = os.pathsep.join(
            [str(fault_dir), env.get("PYTHONPATH", "")]
        ).rstrip(os.pathsep)
    env.update(extra_env or {})
    return env


_RESET_COMMAND = [sys.executable, "-m", "sciencehands.cli", "reset-repo"]


def _run_reset(repo: str, *, fault_dir: Path | None = None, extra_env: dict[str, str] | None = None):
    return subprocess.run(
        [*_RESET_COMMAND, "--repo", repo, "--yes", "--no-scaffold"],
        cwd=REPO_ROOT, env=_reset_env(fault_dir, extra_env),
        capture_output=True, text=True, timeout=600,
    )


def _fault_sitecustomize(directory: Path, point: str) -> Path:
    directory.mkdir()
    (directory / "sitecustomize.py").write_text(
        "import os\n"
        "import time\n"
        "from pathlib import Path\n"
        "from sciencehands.app import reset_repo\n"
        "def fail(*args, **kwargs):\n"
        "    entered = os.getenv('SCIENCEHANDS_LIVE_RESET_ENTERED')\n"
        "    release = os.getenv('SCIENCEHANDS_LIVE_RESET_RELEASE')\n"
        "    if entered:\n"
        "        Path(entered).touch()\n"
        "    if release:\n"
        "        deadline = time.monotonic() + 180\n"
        "        while not Path(release).exists() and time.monotonic() < deadline:\n"
        "            time.sleep(0.1)\n"
        "        if not Path(release).exists():\n"
        "            raise reset_repo.ResetError('test reset barrier timed out')\n"
        "    raise reset_repo.ResetError('injected live reset failure')\n"
        f"reset_repo.{point} = fail\n"
    )
    return directory


def _observer_sitecustomize(directory: Path, record: Path) -> Path:
    """Record live resources at step boundaries without replacing the steps."""
    directory.mkdir()
    (directory / "sitecustomize.py").write_text(
        "import json, os\n"
        "from pathlib import Path\n"
        "from sciencehands.app import reset_repo, runner_lock\n"
        "from tests.live_support import containers_mounting\n"
        f"RECORD = Path({str(record)!r})\n"
        "def observe(step):\n"
        "    root = Path(os.environ['SCIENCEHANDS_RUN_ROOT'])\n"
        "    workspaces = [p for p in root.iterdir() if p.is_dir()] if root.exists() else []\n"
        "    entry = {\n"
        "        'step': step,\n"
        "        'containers': sorted(containers_mounting(root)),\n"
        "        'live_runners': sorted(p.name for p in workspaces if runner_lock.runner_alive(p)),\n"
        "    }\n"
        "    with RECORD.open('a') as handle:\n"
        "        handle.write(json.dumps(entry) + '\\n')\n"
        "def wrap(name):\n"
        "    original = getattr(reset_repo, name)\n"
        "    def observed(*args, **kwargs):\n"
        "        observe(name)\n"
        "        return original(*args, **kwargs)\n"
        "    setattr(reset_repo, name, observed)\n"
        "for name in ('retire_conversations', '_clear_workflow_runs', '_wipe_default_branch'):\n"
        "    wrap(name)\n"
    )
    return directory


def _seed_reset_work(repo: str) -> tuple[str, Path, str]:
    registry = SessionRegistry()
    manager = SessionManager("coadvisor", registry=registry, max_cosolvers=0)
    sid = manager._main_session_id(repo)
    workspace = Path(os.environ["SCIENCEHANDS_RUN_ROOT"]) / sid
    workspace.mkdir(parents=True)
    (workspace / "inbox").mkdir()
    (workspace / "inbox" / "trigger_live-stale.json").write_text('{"key":"stale-inbox"}')
    (workspace / "outbox").mkdir()
    (workspace / "outbox" / "action_live-stale.json").write_text('{"action":"stale"}')
    session = AgentSession(
        session_id=sid, role=AgentRole.COADVISOR, repo=repo,
        tmux_session_name=sid, workspace_dir=str(workspace),
        status=SessionStatus.STOPPED, pending_triggers=[{"key": "stale-pending"}],
    )
    registry.register(session)

    conv_root = workspace / conversation_state.CONVERSATIONS_DIRNAME
    conversation_state.write_state(
        conv_root, epoch=0, spec_fields={"llm_model": "reset-live-test"},
    )
    conversation_id = uuid.uuid5(
        uuid.NAMESPACE_URL, conversation_state.conversation_key(sid, 0)
    ).hex
    event_dir = conv_root / conversation_id / "events"
    event_dir.mkdir(parents=True)
    (event_dir / "event-00000-seed.json").write_text(json.dumps({
        "kind": "MessageEvent", "source": "user", "id": "pre-reset-history",
    }))
    stale = Trigger(
        kind="issue_comment", url="", title="stale", body="must be discarded",
        actor="integration-test", key="stale-spool", repo=repo, number=7,
    )
    control.set_mode(repo, control.RunMode.PAUSED, issue_number=7)
    control.record_pending_stop(repo, sid, resumable=True)
    control.spool_triggers(repo, [trigger_to_dict(stale)], owner_role="coadvisor")
    return sid, workspace, conversation_id


def _start_live_cosolver(repo: str, issue: int) -> tuple[str, Path, str]:
    registry = SessionRegistry()
    manager = SessionManager(registry=registry, max_cosolvers=1)
    sid = _make_cosolver_session_id(repo, issue)
    session = AgentSession(
        session_id=sid, role=AgentRole.COSOLVER, repo=repo,
        tmux_session_name=sid, issue_number=issue,
    )
    marker = f"reset-live-cosolver-{uuid.uuid4().hex}"
    trigger = Trigger(
        kind="cosolver_task", url=f"https://github.com/{repo}/issues/{issue}",
        title="Live agent during repository reset",
        body=(
            f"{marker}. Use a terminal to run `sleep 600`, then finish. Do not "
            "modify files, make GitHub changes, or delegate."
        ),
        actor="integration-test", key=marker, repo=repo, number=issue,
    )
    manager.start_session(
        session, _build_runner_command(str(RUNNER), session, trigger, is_main_role=False),
    )
    workspace = Path(session.workspace_dir)
    conversation_id = wait_for_prompt(workspace, 0, marker)
    return sid, workspace, conversation_id


def _assert_ordinary_start_keeps_hold(tmp_path: Path, repo: str, expected_hold: str) -> None:
    starter = LiveDaemon.launch_from_cli(tmp_path, repo, keep_hold=False)
    try:
        starter.wait_started()
        starter.wait_cycles(2)
        assert control.read_control(repo).reset_hold == expected_hold
        assert containers_mounting(Path(os.environ["SCIENCEHANDS_RUN_ROOT"])) == set()
    finally:
        starter.stop()
    run_cli_result(repo, "resume")
    assert control.read_control(repo).reset_hold == expected_hold


def test_live_repository_reset_discards_old_work_and_retires_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _target_repo()
    require_live_environment(LIVE_AGENT_ENV)
    isolate_live_runtime(tmp_path, monkeypatch)
    sid, workspace, conversation_id = _seed_reset_work(repo)
    seeded = _seed_github(repo)

    with ExitStack() as cleanup:
        cleanup.callback(restore_tmp_path_ownership, tmp_path)
        cleanup.callback(stop_registered_sessions, tmp_path, repo)
        live_sid, live_ws, live_conv = _start_live_cosolver(repo, seeded["issue"])
        live_container = (live_ws / "container.id").read_text().strip()
        assert containers_mounting(live_ws) == {live_container}
        assert runner_lock.runner_alive(live_ws) is True

        record = tmp_path / "reset-observations.jsonl"
        result = _run_reset(repo, fault_dir=_observer_sitecustomize(tmp_path / "observer", record))
        assert result.returncode == 0, f"reset-repo failed:\n{result.stdout}\n{result.stderr}"
        assert "default branch wiped  yes" in result.stdout
        assert sid in result.stdout and live_sid in result.stdout
        assert "conversations retired 2" in result.stdout

        # Teardown precedes retirement and every GitHub mutation, observed
        # independently at each boundary rather than inferred from log order.
        observations = [json.loads(line) for line in record.read_text().splitlines()]
        steps = [entry["step"] for entry in observations]
        assert steps[0] == "retire_conversations", steps
        assert "_clear_workflow_runs" in steps and "_wipe_default_branch" in steps
        for entry in observations:
            assert entry["containers"] == [] and entry["live_runners"] == [], entry
        out = result.stdout
        assert out.index("Stopping live agent sessions") < out.index("Retiring persisted")
        assert out.index("Retiring persisted") < out.index("Cancelling unfinished workflow runs")

        assert not tmux_session_exists(sanitize_tmux_name(live_sid))
        state = control.read_control(repo)
        assert state.reset_hold == ""
        assert state.pending_stops == []
        assert state.stopped_sessions == []
        assert state.completed_stops == []
        assert state.work_generation == 1
        assert state.issues.get(7) is control.RunMode.PAUSED
        assert control.read_spool(repo, owner_role="coadvisor") == []
        assert list((workspace / "inbox").glob("trigger_*.json")) == []
        assert list((workspace / "outbox").glob("action_*.json")) == []
        registry = SessionRegistry()
        for retired_sid, ws, conv in ((sid, workspace, conversation_id), (live_sid, live_ws, live_conv)):
            session = registry.get_by_id(retired_sid)
            assert session is not None and session.status is SessionStatus.STOPPED
            assert session.pending_triggers == []
            conv_state = conversation_state.read_state(ws / "agent_conversations")
            assert conversation_state.current_epoch(conv_state) == 1
            assert (ws / "agent_conversations" / conv / "events").is_dir()

        names = _gh("api", f"repos/{repo}/contents", "--jq", ".[].name").stdout.splitlines()
        assert names == ["README.md"]
        assert seeded["path"] not in names
        branch_ref = _gh("api", f"repos/{repo}/git/ref/heads/{seeded['branch']}", check=False)
        assert branch_ref.returncode != 0, "Seeded branch survived the reset"
        issue_state = _gh(
            "issue", "view", str(seeded["issue"]), "--repo", repo, "--json", "state", "--jq", ".state",
            check=False,
        )
        assert issue_state.returncode != 0 or issue_state.stdout.strip() == "CLOSED"

        # A post-reset owner must not revive pre-reset work or sessions.
        daemon = LiveDaemon.launch_from_cli(tmp_path, repo, keep_hold=False)
        cleanup.callback(daemon.stop)
        daemon.wait_started()
        daemon.wait_cycles(3)
        assert containers_mounting(tmp_path / "runs") == set()
        registry.refresh()
        for retired_sid, ws in ((sid, workspace), (live_sid, live_ws)):
            assert registry.get_by_id(retired_sid).status is SessionStatus.STOPPED
            fresh = uuid.uuid5(
                uuid.NAMESPACE_URL, conversation_state.conversation_key(retired_sid, 1)
            ).hex
            assert not (ws / "agent_conversations" / fresh).exists()
        assert control.read_spool(repo, owner_role="coadvisor") == []
        assert list((workspace / "inbox").glob("trigger_*.json")) == []


def test_live_reset_failure_before_remote_mutation_keeps_safety_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _target_repo()
    isolate_live_runtime(tmp_path, monkeypatch)
    branch, before_sha = _repo_head(repo)
    fault_dir = _fault_sitecustomize(tmp_path / "fault-before", "stop_sessions")

    result = _run_reset(repo, fault_dir=fault_dir)
    assert result.returncode != 0
    output = result.stdout + result.stderr
    assert "injected live reset failure" in output
    assert "remains held" in output
    assert "Wiping the default branch" not in output
    assert control.read_control(repo).reset_hold == "failed"
    assert _repo_head(repo) == (branch, before_sha)

    _assert_ordinary_start_keeps_hold(tmp_path, repo, "failed")

    recovery = _run_reset(repo)
    assert recovery.returncode == 0, f"explicit reset recovery failed:\n{recovery.stdout}\n{recovery.stderr}"
    assert control.read_control(repo).reset_hold == ""


@pytest.mark.parametrize("interruption", ["failure", "kill"])
def test_live_interrupted_partial_reset_preserves_newer_request_and_recovers(
    interruption: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _target_repo()
    isolate_live_runtime(tmp_path, monkeypatch)
    branch, before_sha = _repo_head(repo)
    entered = tmp_path / "reset-fault-entered"
    release = tmp_path / "reset-fault-release"
    fault_dir = _fault_sitecustomize(tmp_path / "fault-after-wipe", "_purge_issues")
    output_path = tmp_path / "reset-output.log"

    with output_path.open("w") as output_file:
        process = subprocess.Popen(
            [*_RESET_COMMAND, "--repo", repo, "--yes", "--no-scaffold"],
            cwd=REPO_ROOT,
            env=_reset_env(fault_dir, {
                "SCIENCEHANDS_LIVE_RESET_ENTERED": str(entered),
                "SCIENCEHANDS_LIVE_RESET_RELEASE": str(release),
                "PYTHONUNBUFFERED": "1",
            }),
            stdout=output_file, stderr=subprocess.STDOUT,
        )
        try:
            wait_until(
                lambda: entered.exists() or process.poll() is not None,
                "reset reached the post-wipe fault barrier", timeout=600,
            )
            assert entered.exists(), f"reset exited before the barrier ({process.returncode})"
            assert control.read_control(repo).reset_hold == "active"
            # A newer operator request arrives while the reset owns the scope.
            pause = run_cli_result(repo, "pause")
            assert pause.returncode == 0, pause.stderr
            if interruption == "kill":
                os.kill(process.pid, signal.SIGKILL)
                process.wait(timeout=30)
            else:
                release.touch()
                assert process.wait(timeout=600) != 0
        finally:
            release.touch()
            if process.poll() is None:
                process.kill()
                process.wait(timeout=10)
    output = output_path.read_text(errors="replace")

    # Reported progress matches the actual remote state.
    assert "Wiping the default branch" in output and "Clearing issues" in output
    _, after_sha = _repo_head(repo)
    assert after_sha != before_sha
    assert "Clearing workflow runs" not in output

    expected_hold = "active" if interruption == "kill" else "failed"
    state = control.read_control(repo)
    assert state.reset_hold == expected_hold
    assert state.mode is control.RunMode.PAUSED

    _assert_ordinary_start_keeps_hold(tmp_path, repo, expected_hold)
    # The helper's resume is itself a newer request; record a non-default one
    # again so recovery restoring a stale snapshot would be detectable.
    pause = run_cli_result(repo, "pause")
    assert pause.returncode == 0, pause.stderr

    recovery = _run_reset(repo)
    assert recovery.returncode == 0, f"explicit reset recovery failed:\n{recovery.stdout}\n{recovery.stderr}"
    state = control.read_control(repo)
    assert state.reset_hold == ""
    assert state.mode is control.RunMode.PAUSED, (
        "Reset recovery overwrote the newer operator pause"
    )
