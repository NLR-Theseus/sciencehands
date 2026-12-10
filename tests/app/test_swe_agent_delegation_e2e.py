"""Paid, live Co-Advisor -> outbox -> SWE agent -> GitHub PR lifecycle.

Requires Docker, tmux, configured GH_TOKEN/LLM settings, and REPO pointing at a
disposable GitHub repository. Creates and closes an issue/PR and deletes the
test branch; never merges. Run with --run-integration -s.
"""

from __future__ import annotations

import base64
from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import time
from urllib.parse import quote
import uuid

import pytest

from sciencehands.app import runner_lock, transcript_turns
from sciencehands.app.actions import execute_actions, scan_all_outboxes
from sciencehands.app.app import _build_runner_command
from sciencehands.app.data_models import AgentRole, AgentSession, SessionStatus, Trigger
from sciencehands.app.session_manager import SessionManager, SessionRegistry
from tests.live_support import require_live_environment, restore_tmp_path_ownership


def _gh(*args: str) -> str:
    return subprocess.run(
        ["gh", *args], check=True, capture_output=True, text=True, timeout=60
    ).stdout.strip()


def _tool_results(workspace: Path, tool: str) -> list[dict]:
    results = []
    for path in sorted(workspace.glob("agent_conversations/*/events/*.json")):
        event = json.loads(path.read_text())
        if event.get("kind") != "ObservationEvent":
            continue
        if not event.get("tool_name", "").endswith(tool):
            continue
        assert event["observation"].get("is_error") is False, event["observation"]
        for block in event["observation"].get("content", []):
            if block.get("type") == "text" and block["text"].lstrip().startswith("{"):
                data = json.loads(block["text"])
                results.append(data.get("data", data))
    return results


def _cleanup_github(repo: str, issue_url: str, branch_prefix: str) -> None:
    refs = json.loads(_gh("api", f"repos/{repo}/git/matching-refs/heads/{branch_prefix}"))
    for ref in refs:
        assert ref["ref"].startswith(f"refs/heads/{branch_prefix}")
        branch = ref["ref"].removeprefix("refs/heads/")
        prs = json.loads(_gh(
            "pr", "list", "--repo", repo, "--state", "open",
            "--head", branch, "--json", "number",
        ))
        for pr in prs:
            _gh("pr", "close", str(pr["number"]), "--repo", repo)
        _gh("api", "--method", "DELETE", f"repos/{repo}/git/{ref['ref']}")
    _gh("issue", "close", issue_url)


@pytest.mark.integration
@pytest.mark.docker
@pytest.mark.llm
@pytest.mark.network
@pytest.mark.slow
def test_swe_agent_delegation_lifecycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    require_live_environment(
        ("REPO", "GH_TOKEN", "LLM_API_KEY", "LLM_MODEL", "LLM_BASE_URL",
         "SCIENCEHANDS_AGENT_SERVER_IMAGE"),
        executables=("docker", "tmux", "gh"),
    )

    repo = os.environ["REPO"]
    run_root = tmp_path / "runs"
    monkeypatch.setenv("SCIENCEHANDS_RUN_ROOT", str(run_root))
    monkeypatch.setenv("SCIENCEHANDS_PERSIST_CONVERSATIONS", "1")
    from sciencehands import settings as sh_settings

    secrets_path = sh_settings.secrets_env_file()
    secrets_path.parent.mkdir(parents=True, exist_ok=True)
    secrets_path.write_text(f"GH_TOKEN={os.environ['GH_TOKEN']}\n", encoding="utf-8")
    secrets_path.chmod(0o600)
    monkeypatch.setenv("SCIENCEHANDS_HOME", str(secrets_path.parent))
    registry = SessionRegistry(path=tmp_path / "sessions.json")
    manager = SessionManager(registry=registry, max_cosolvers=0, max_swe_agents=1)
    runner = str(Path(__file__).resolve().parents[2] / "sciencehands/app/base_runner.py")
    marker = f"swe-delegation-{uuid.uuid4().hex}"
    filename = f"{marker}.txt"
    content = f"{marker}\n"
    issue_url = _gh(
        "issue", "create", "--repo", repo, "--title", "[Integration test] SWE delegation lifecycle",
        "--body", (
            "Tracking issue for an automated paid SWE delegation test. "
            "The Co-Advisor supplies the task through delegation, not this issue. "
            "The test closes its issue and PR without merging."
        ),
    )
    issue_number = int(issue_url.rsplit("/", 1)[1])
    branch_prefix = f"sciencehands/issue-{issue_number}-"

    with ExitStack() as cleanup:
        cleanup.callback(_cleanup_github, repo, issue_url, branch_prefix)
        cleanup.callback(restore_tmp_path_ownership, tmp_path)

        def stop_sessions() -> None:
            for session in list(registry.sessions.values()):
                manager.stop_session(session.session_id)

        cleanup.callback(stop_sessions)
        coadvisor = AgentSession(
            session_id=f"sh_test_swe_delegation_{uuid.uuid4().hex}",
            role=AgentRole.COADVISOR,
            repo=repo,
            status=SessionStatus.STARTING,
        )
        coadvisor.tmux_session_name = coadvisor.session_id
        trigger = Trigger(
            kind="discussion_comment",
            repo=repo,
            number=None,
            url=f"https://github.com/{repo}/discussions",
            title=f"Delegate integration task {marker}",
            body=(
                "This is an isolated delegation acceptance test, not a team-management "
                "request. Call delegate_to_swe_agent exactly once with issue_url "
                f"{issue_url} and task_description: "
                f"'Create {filename} at the repository root with exactly {marker} "
                "followed by one newline. Do not modify existing files. Call "
                "task_intake first; if it fails, stop and report the error without "
                "using terminal commands to repair or bypass it. Commit the change "
                "and open a PR through open_or_update_pull_request. Do not merge.' "
                "Do not do the task yourself, recruit anyone, change team files, "
                "or delegate again. Finish after the delegation tool succeeds."
            ),
            actor="integration-test",
            key=marker,
        )
        manager.start_session(
            coadvisor, _build_runner_command(runner, coadvisor, trigger)
        )
        deadline = time.monotonic() + int(os.getenv("SCIENCEHANDS_E2E_TIMEOUT", "900"))
        delegated = []
        swe = None
        while time.monotonic() < deadline:
            actions = scan_all_outboxes(manager)
            delegated.extend(a for a in actions if a.action == "launch_swe_agent")
            execute_actions(actions, manager, runner, dry_run=False)
            workers = [s for s in registry.sessions.values() if s.role == AgentRole.SWE_AGENT]
            assert len(workers) <= 1, "Co-Advisor delegated more than once"
            for session in registry.sessions.values():
                workspace = Path(session.workspace_dir)
                status_file = workspace / "status.json"
                if status_file.exists():
                    status = json.loads(status_file.read_text())
                    assert status["status"] != "crashed", (
                        f"{session.role} crashed; inspect {workspace / 'runner.log'}"
                    )
                if runner_lock.runner_alive(workspace) is False:
                    log = (workspace / "runner.log").read_text()
                    assert (
                        "[launcher] runner exited with code " not in log
                        or "[launcher] runner exited with code 0 " in log
                    ), (
                        f"Runner failed; inspect {workspace / 'runner.log'}"
                    )
            if workers:
                swe = workers[0]
                log = Path(swe.workspace_dir) / "runner.log"
                if (
                    runner_lock.runner_alive(swe.workspace_dir) is False
                    and "[launcher] runner exited with code 0 " in log.read_text()
                ):
                    break
            time.sleep(2)
        else:
            pytest.fail(f"Delegation lifecycle timed out; inspect {run_root}")

        assert swe is not None
        assert len(delegated) == 1
        assert delegated[0].payload["issue_url"] == issue_url
        assert swe.issue_number == issue_number
        assert _tool_results(Path(coadvisor.workspace_dir), "delegate_to_swe_agent")[0]["success"]
        swe_workspace = Path(swe.workspace_dir)
        turns = transcript_turns.load(swe_workspace)
        assert turns and turns[0].trigger["kind"] == "swe_agent_task"
        assert delegated[0].payload["task_description"] in turns[0].prompt
        assert marker in transcript_turns.render_turn(turns[0]).full
        intakes = _tool_results(swe_workspace, "task_intake")
        assert intakes and all(result.get("success") is True for result in intakes), intakes
        assert intakes[0]["metrics"]["branch_action"] == "created_new"
        branch = intakes[0]["branch"]
        assert branch.startswith(branch_prefix)
        pr_results = _tool_results(swe_workspace, "open_or_update_pull_request")
        assert pr_results and all(result.get("success") is True for result in pr_results), pr_results

        prs = json.loads(_gh(
            "pr", "list", "--repo", repo, "--head", branch, "--state", "open",
            "--json", "number,url,headRefName",
        ))
        assert len(prs) == 1, prs
        pr = prs[0]
        files = json.loads(_gh(
            "api", f"repos/{repo}/pulls/{pr['number']}/files", "--paginate",
        ))
        assert filename in {file["filename"] for file in files}
        assert all(
            file["status"] == "added"
            and (file["filename"] == filename or file["filename"].startswith(".sciencehands/"))
            for file in files
        ), files
        remote_file = json.loads(_gh(
            "api", f"repos/{repo}/contents/{filename}?ref={quote(branch, safe='')}",
        ))
        assert base64.b64decode(remote_file["content"]).decode() == content
        status = json.loads((swe_workspace / "status.json").read_text())
        assert status["status"] == "stopped"
        assert status["detail"] == "swe-agent task complete; exiting"
        usage = json.loads((swe_workspace / "usage.json").read_text())
        assert usage["combined"]["prompt_tokens"] > 0
        assert usage["combined"]["completion_tokens"] > 0
        container_id = (swe_workspace / "container.id").read_text().strip()
        running = subprocess.run(
            ["docker", "ps", "-q", "--no-trunc", "--filter", f"id={container_id}"],
            check=True, capture_output=True, text=True, timeout=30,
        ).stdout.strip()
        assert not running, "Ephemeral SWE container did not shut down"
        registry.reconcile_tmux()
        assert registry.get_by_id(swe.session_id).status == SessionStatus.STOPPED
        print(f"Verified live delegation, intake, PR {pr['url']}, and clean SWE shutdown")
