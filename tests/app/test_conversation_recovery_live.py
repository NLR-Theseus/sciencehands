"""Paid regression using real GitHub, LiteLLM, Docker and RemoteConversation.

Run with --run-integration, SCIENCEHANDS_LIVE_GH_REPO (a test repository),
GH_TOKEN (a human account), GitHub App credentials, LLM_API_KEY/LLM_BASE_URL,
and SCIENCEHANDS_AGENT_SERVER_IMAGE. Creates and closes one test issue.
"""

from __future__ import annotations

import os
import socket
import time
import uuid
from pathlib import Path

import pytest
import requests
from openhands.sdk import LLM, Agent, Conversation, RemoteConversation
from openhands.sdk.context.condenser import LLMSummarizingCondenser
from openhands.sdk.conversation.exceptions import ConversationRunError
from sciencehands.app.loopback_workspace import LoopbackDockerWorkspace as DockerWorkspace
from pydantic import SecretStr

from sciencehands.app import conversation_state, recovery_notifications
from sciencehands.app.app import GitHubClient, poll_issue_and_pr_issue_comments
from sciencehands.app.base_runner import (
    _ConversationRunner, _TurnObservation, _conversation_persistence,
)
from sciencehands.app.conversation_health import (
    iter_events, previous_failure, read_health, write_json,
)
from sciencehands.app.data_models import Trigger
from sciencehands.app.gh_app_auth import InstallationTokenManager, mint_jwt, verify_app
from sciencehands.app.transcript import render
from sciencehands.common import detect_platform
from sciencehands.github_host import api_base
from sciencehands.viewer.event_reader import discover_sessions
from tests.live_support import (
    DEFAULT_LIVE_GH_REPO,
    ensure_live_repo_accessible,
    restore_tmp_path_ownership,
    temporary_environment,
)

pytestmark = [
    pytest.mark.integration, pytest.mark.docker, pytest.mark.network,
    pytest.mark.llm, pytest.mark.slow,
]


def _run_turn(
    workspace: Path, conv_dir: Path, conversation: RemoteConversation, trigger: Trigger,
) -> tuple[_ConversationRunner, _TurnObservation]:
    observation = _TurnObservation(workspace, conv_dir, "coadvisor")
    observation.begin(trigger)
    conversation.send_message(
        "Reply with RECOVERY_LIVE_OK and finish. Do not access files, networks or tools "
        "other than finish. This is a synthetic integration-test request."
    )
    runner = _ConversationRunner(
        conversation, "coadvisor", on_complete=observation.finish,
    )
    runner.ensure_running(trigger.key)
    deadline = time.monotonic() + 180
    while runner.is_alive and time.monotonic() < deadline:
        time.sleep(0.2)
    assert not runner.is_alive, "RemoteConversation exceeded the live-test deadline"
    return runner, observation


def test_live_failed_conversation_posts_one_recovery_reply_and_recovers(tmp_path):
    required = (
        "GH_TOKEN", "LLM_API_KEY",
        "LLM_BASE_URL", "SCIENCEHANDS_AGENT_SERVER_IMAGE",
    )
    if any(not os.getenv(key) for key in required):
        pytest.skip("Explicit live GitHub/LLM/Docker test settings are required")
    repo = os.getenv("SCIENCEHANDS_LIVE_GH_REPO", DEFAULT_LIVE_GH_REPO)
    ensure_live_repo_accessible(repo)
    if not any(part in repo.lower() for part in ("test", "staging", "sandbox")):
        pytest.fail("SCIENCEHANDS_LIVE_GH_REPO must be a test/staging/sandbox repository")
    manager = InstallationTokenManager.from_env(repo=repo)
    if manager is None:
        pytest.skip("Independent GitHub App credentials are required for bot replies")

    human = GitHubClient(api_base(), os.environ["GH_TOKEN"])
    human_login = human.get("/user")["login"]
    app = verify_app(mint_jwt(manager.client_id, manager.private_key_pem), manager.client_id)
    bot_login = f"{app['slug']}[bot]"
    assert human_login.lower() != bot_login.lower()
    issue = None
    identifier = uuid.uuid4().hex[:12]
    workspace_dir = tmp_path / f"sh_coadvisor_live_{identifier}"
    workspace_dir.mkdir()
    llm = LLM(
        model=os.getenv("LLM_MODEL", "litellm_proxy/gpt-5-mini"),
        base_url=os.environ["LLM_BASE_URL"],
        api_key=SecretStr(os.environ["LLM_API_KEY"]),
        usage_id=f"issue-245-live-{identifier}",
        num_retries=0, timeout=60, max_output_tokens=1024, stream=False,
        reasoning_effort="low", drop_params=True,
    )
    condenser = LLMSummarizingCondenser(
        llm=llm.model_copy(update={"usage_id": f"issue-245-condenser-{identifier}"}),
    )
    bot_token = manager.current()
    try:
        bot = GitHubClient(api_base(), bot_token)
        issue = human.post(f"/repos/{repo}/issues", {
            "title": f"[live-test] Conversation recovery regression {identifier}",
            "body": "Synthetic paid integration test for sciencehands#245. Closed automatically.",
        })
        with temporary_environment(
            SCIENCEHANDS_PERSIST_CONVERSATIONS="1",
            SCIENCEHANDS_RUN_TIMEOUT_SECONDS="120",
            OH_CONVERSATIONS_PATH=None,
            OH_SECRET_KEY=None,
        ):
            conv_id, mount = _conversation_persistence(
                str(workspace_dir), workspace_dir.name, spec_fields={"live_test": identifier},
            )
            assert conv_id is not None and mount is not None
            with socket.socket() as available_port:
                available_port.bind(("127.0.0.1", 0))
                port = available_port.getsockname()[1]
            with DockerWorkspace(
                server_image=os.environ["SCIENCEHANDS_AGENT_SERVER_IMAGE"],
                host_port=port, platform=detect_platform(), volumes=[mount],
                forward_env=["OH_CONVERSATIONS_PATH", "OH_SECRET_KEY"],
            ) as docker_workspace:
                healthy = Conversation(
                    agent=Agent(
                        llm=llm, tools=[], condenser=condenser,
                    ),
                    workspace=docker_workspace,
                    conversation_id=conv_id, visualizer=None, max_iteration_per_run=3,
                )
                assert isinstance(healthy, RemoteConversation)
                try:
                    initial = Trigger(
                        kind="init", url="", title="paid success control", body=None,
                        actor=None, key="control", repo=repo,
                    )
                    runner, observation = _run_turn(
                        workspace_dir, workspace_dir / "agent_conversations" / conv_id.hex,
                        healthy, initial,
                    )
                    runner.check_exception()
                    assert observation.completion_detail == "agent turn complete"
                    assert read_health(observation.conv_dir).execution_status in {"finished", "idle"}
                    usage = healthy.conversation_stats.get_combined_metrics().accumulated_token_usage
                    assert usage.completion_tokens > 0
                    assert recovery_notifications.notify_pending(workspace_dir, bot, bot_login) == 0
                finally:
                    healthy.close()

                # An invalid model exercises a real LiteLLM error, not a fake server
                # or a fabricated exception/status event.
                conversation_state.record_reset(workspace_dir / "agent_conversations")
                failed_id, _ = _conversation_persistence(
                    str(workspace_dir), workspace_dir.name, spec_fields={"live_test": identifier},
                )
                assert failed_id is not None and failed_id != conv_id
                bad_llm = llm.model_copy(update={
                    "model": f"litellm_proxy/sciencehands-missing-model-{identifier}",
                })
                failed = Conversation(
                    agent=Agent(
                        llm=bad_llm, tools=[], condenser=condenser,
                    ),
                    workspace=docker_workspace,
                    conversation_id=failed_id, visualizer=None, max_iteration_per_run=3,
                )
                try:
                    incoming = human.post(f"/repos/{repo}/issues/{issue['number']}/comments", {
                        "body": f"@Sciencehands recovery regression {identifier}",
                    })
                    state = {
                        "seen": {"comment_ids": []},
                        "watermarks": {"issue_comments_after": incoming["created_at"]},
                    }
                    triggers = poll_issue_and_pr_issue_comments(
                        bot, repo, "sciencehands", "@Sciencehands", bot_login, state,
                    )
                    trigger = next(t for t in triggers if t.key == str(incoming["id"]))
                    failed_dir = workspace_dir / "agent_conversations" / failed_id.hex
                    runner, observation = _run_turn(workspace_dir, failed_dir, failed, trigger)
                    assert runner.last_error is not None, "LiteLLM must actually reject the model"
                    with pytest.raises(ConversationRunError):
                        runner.check_exception()
                    health = read_health(failed_dir)
                    assert health.execution_status == "error"
                    assert health.observed_steps == 0 and health.agent_responses == 0
                    assert any(
                        event.get("kind") == "ConversationStateUpdateEvent"
                        and event.get("key") == "execution_status"
                        and event.get("value") == "error"
                        for event in iter_events(failed_dir)
                    ), "The real SDK must persist the error event"
                    for _ in range(3):
                        runner.check_exception()
                        runner.record_completion(
                            lambda status, detail: write_json(workspace_dir / "status.json", {
                                "status": status, "detail": detail, "ts": time.time(),
                            }),
                            observation.completion_detail,
                        )
                    summary = discover_sessions(tmp_path, tmp_path / "missing-registry.json")[0]
                    assert summary.status == "idle"
                    assert summary.execution_status == "error"
                    assert "agent turn complete" not in summary.status_detail
                    transcript = render(
                        role="coadvisor", session_id=workspace_dir.name, messages=[],
                        status=summary.status, conversation_status=summary.execution_label,
                    )
                    assert "**Runner status:** idle" in transcript
                    assert "**Conversation execution:** error" in transcript
                    assert recovery_notifications.notify_pending(workspace_dir, bot, bot_login) == 1
                    assert recovery_notifications.notify_pending(workspace_dir, bot, bot_login) == 0
                    comments = human.get(f"/repos/{repo}/issues/{issue['number']}/comments")
                    notices = [
                        comment for comment in comments
                        if "sciencehands:recovery:" in comment["body"]
                    ]
                    assert len(notices) == 1
                    assert notices[0]["user"]["login"].lower() == bot_login.lower()
                    assert "recovery needed" in notices[0]["body"]
                    assert "Traceback" not in notices[0]["body"]
                finally:
                    failed.close()

                conversation_state.record_reset(workspace_dir / "agent_conversations")
                recovered_id, _ = _conversation_persistence(
                    str(workspace_dir), workspace_dir.name, spec_fields={"live_test": identifier},
                )
                assert recovered_id is not None and recovered_id != failed_id
                recovered_dir = workspace_dir / "agent_conversations" / recovered_id.hex
                assert read_health(recovered_dir).execution_status == "unknown"
                prior = previous_failure(workspace_dir)
                assert prior is not None and prior[0] == failed_id.hex
                recovered = Conversation(
                    agent=Agent(
                        llm=llm, tools=[], condenser=condenser,
                    ),
                    workspace=docker_workspace,
                    conversation_id=recovered_id, visualizer=None, max_iteration_per_run=3,
                )
                try:
                    runner, observation = _run_turn(
                        workspace_dir, recovered_dir, recovered,
                        Trigger(
                            kind="init", url="", title="recovery control", body=None,
                            actor=None, key="recovered", repo=repo,
                        ),
                    )
                    runner.check_exception()
                    assert observation.completion_detail == "agent turn complete"
                    assert read_health(failed_dir).execution_status == "error"
                    assert recovery_notifications.notify_pending(workspace_dir, bot, bot_login) == 0
                    print(f"LIVE_RECOVERY_OK: {issue['html_url']}")
                finally:
                    recovered.close()
    finally:
        try:
            try:
                if issue is not None:
                    response = human.session.patch(
                        f"{human.api_base}/repos/{repo}/issues/{issue['number']}",
                        json={"state": "closed"}, timeout=30,
                    )
                    response.raise_for_status()
            finally:
                response = requests.delete(
                    f"{human.api_base}/installation/token",
                    headers={"Authorization": f"Bearer {bot_token}"}, timeout=30,
                )
                response.raise_for_status()
        finally:
            restore_tmp_path_ownership(tmp_path)
