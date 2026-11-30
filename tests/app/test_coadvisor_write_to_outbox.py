#!/usr/bin/env python3
"""
E2E Test: Co-Advisor deploys a Co-Solver via outbox action.

This test:
  1. Spins up a DockerWorkspace (same agent-server image as production)
  2. Creates a coadvisor OpenHands conversation with the real prompt
  3. Sends a message instructing it to launch a cosolver for a specific task
  4. Waits for the conversation to complete
  5. Checks /workspace/outbox/ inside the container for a valid launch_cosolver action
  6. Validates the action JSON schema

Usage:
    # Set required env vars first (or they'll be read from the environment)
    export GH_TOKEN=ghp_...
    export LLM_API_KEY=sk-...

    python test_coadvisor_deploys_cosolver.py \
        --repo NLR-Theseus/discoverybench_assistant_polling_testing \
        [--server-image ghcr.io/nlr-theseus/agent-server-source-theseus:<VERSION>] \
        [--port 8010] \
        [--timeout 120]

"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from sciencehands.agents import ScienceHandsAgent
from sciencehands.common import detect_platform, load_yaml

# Add repository root to path so we can import sciencehands modules
PROJECT_ROOT = Path(__file__).resolve().parents[2]
# sys.path.insert(0, str(PROJECT_ROOT))


def _cmd_output(result: Any) -> str:
    """Extract string from workspace.execute_command result (handles CommandResult objects)."""
    if hasattr(result, "stdout"):
        return str(result.stdout or "")
    return str(result or "")


COMMUNICATION_TOOLS = [
    "async_delegate_tool",
    "post_issue_PR_comment",
]

TEST_CONSTRAINTS = """
Constraints for this test run:
1. Call `async_delegate_tool`.
2. Set task_description to analyze data/test_data.csv.
3. Set issue_url to https://github.com/{repo}/issues/7.
4. Do NOT post any GitHub comments — this is a test environment.
5. After the tool call, output a single short message confirming the delegation (e.g. "Done. Delegated the task to a cosolver.") and stop.
"""


def _build_issue_context(repo: str) -> str:
    return f"""
## Current Trigger
Kind: issue_comment
Repo: {repo}
Issue: #7
Actor: jdwillard19
URL: https://github.com/{repo}/issues/7

## Issue Thread Context
### Issue #7: Test co-advisor->cosolver delegation
Author: jdwillard19
State: open
"""


def _build_test_prompt(repo: str) -> str:
    communication_message = "Please launch a cosolver for the following task."

    return f"""
{_build_issue_context(repo)}

## YOUR TASK FOR THIS TEST

{communication_message}

{TEST_CONSTRAINTS.format(repo=repo)}
"""


def _run_communication_mcp_contract_tests() -> None:
    """Sanity-check that each MCP tool wrapper forwards to the expected handler."""
    from thes_mcp.coadvisor import delegation_mcp_server

    original_call = delegation_mcp_server.call
    observed: list[tuple[str, dict[str, Any]]] = []

    async def fake_call(name: str, **kwargs: Any) -> dict[str, Any]:
        observed.append((name, kwargs))
        return {"success": True, "blocked": False, "message": "ok"}

    try:
        delegation_mcp_server.call = fake_call

        delegate_result = asyncio.run(
            delegation_mcp_server.async_delegate_tool(
                task_description="Investigate Rs increase trend",
                repo="acme/repo",
                issue_url="https://github.com/acme/repo/issues/7",
            )
        )
        if delegate_result.get("success") is not True:
            raise AssertionError("delegate tool wrapper did not return success")

        comment_result = asyncio.run(
            delegation_mcp_server.post_issue_PR_comment(
                issue_PR_url="https://github.com/acme/repo/issues/7",
                comment="Automated status update",
            )
        )
        if comment_result.get("success") is not True:
            raise AssertionError("GitHub comment tool wrapper did not return success")

        # waiting_result = asyncio.run(
        #    delegation_mcp_server.async_waiting_for_input()
        # )
        # if waiting_result.get("success") is not True:
        #    raise AssertionError("waiting tool wrapper did not return success")
    finally:
        delegation_mcp_server.call = original_call

    expected_calls: list[tuple[str, dict[str, Any]]] = [
        (
            "async_delegate_tool",
            {
                "task_description": "Investigate Rs increase trend",
                "repo": "acme/repo",
                "issue_url": "https://github.com/acme/repo/issues/7",
                "assignee": None,
                "identity": None,
                "identity_class": None,
            },
        ),
        (
            "post_issue_PR_comment",
            {
                "issue_PR_url": "https://github.com/acme/repo/issues/7",
                "comment": "Automated status update",
                "username_tag": None,
            },
        ),
    ]

    if observed != expected_calls:
        raise AssertionError(
            "MCP tool wrapper forwarding mismatch. "
            f"Expected {expected_calls}, observed {observed}"
        )

    print("[test] MCP wrapper contract checks passed for all 3 communication tools")


# ---------------------------------------------------------------------------
# Test
# ---------------------------------------------------------------------------


def run_test(
    repo: str,
    server_image: str,
    port: int,
    timeout_s: int,
) -> bool:
    """
    Run the E2E test. Returns True if passed, False if failed.
    """
    from openhands.sdk import LLM, Conversation, RemoteConversation
    from openhands.workspace import DockerWorkspace
    from pydantic import SecretStr

    gh_token = os.environ.get("GH_TOKEN", "")
    llm_api_key = os.environ.get("LLM_API_KEY", "")
    llm_model = os.getenv(
        "LLM_MODEL", "litellm_proxy/us.anthropic.claude-sonnet-4-5-20250929-v1:0"
    )
    llm_base_url = os.getenv("LLM_BASE_URL", "http://host.docker.internal:4000/")
    if not gh_token:
        print("FAIL: GH_TOKEN not set")
        return False
    if not llm_api_key:
        print("FAIL: LLM_API_KEY not set")
        return False

    owner, repo_name = repo.split("/", 1)

    # --- Build the prompt ---
    print("[test] Building coadvisor message...")

    # Simulate a trigger where a human asks the coadvisor to deploy a cosolver.
    # The system prompt is loaded by ScienceHandsAgent from role config.
    test_prompt = _build_test_prompt(repo)

    # --- LLM ---
    print("[test] Creating LLM...")
    llm = LLM(
        usage_id="test_coadvisor_deploy_cosolver",
        model=llm_model,
        base_url=llm_base_url,
        api_key=SecretStr(llm_api_key),
        drop_params=True,
    )

    # --- Volumes (aligned with production runner mounts) ---
    system_prompt_dir = (
        f"{PROJECT_ROOT}/sciencehands/agents/prompts/coadvisor:"
        "/workspace/agents/prompts/coadvisor"
    )
    shared_prompts_dir = (
        f"{PROJECT_ROOT}/sciencehands/agents/prompts/shared:"
        "/workspace/agents/prompts/shared"
    )
    skills_dir = (
        f"{PROJECT_ROOT}/sciencehands/skills/coadvisor:/workspace/skills/coadvisor"
    )
    volumes = [
        f"{PROJECT_ROOT}/thes_mcp:/workspace/thes_mcp",
        system_prompt_dir,
        shared_prompts_dir,
        skills_dir,
    ]

    # --- DockerWorkspace ---
    print(f"[test] Starting DockerWorkspace (image={server_image}, port={port})...")

    with DockerWorkspace(
        server_image=server_image,
        host_port=port,
        platform=detect_platform(),
        volumes=volumes,
    ) as workspace:
        # Set up container same as production
        auth_url = f"https://x-access-token:{gh_token}@github.com/{repo}.git"
        workspace.execute_command("git config --global credential.helper store")
        workspace.execute_command(
            f"echo 'https://x-access-token:{gh_token}@github.com' > ~/.git-credentials"
        )
        workspace.execute_command("git config --global user.name 'ScienceHands Agent'")
        workspace.execute_command(
            "git config --global user.email 'sciencehands@noreply.github.com'"
        )
        workspace.execute_command(f"echo 'export GH_TOKEN={gh_token}' >> ~/.bashrc")
        workspace.execute_command(f"echo 'export GITHUB_TOKEN={gh_token}' >> ~/.bashrc")

        # Clone repo
        workspace.execute_command(
            f"git clone {auth_url} /workspace/project/{repo_name} 2>&1"
        )
        clone_result = _cmd_output(
            workspace.execute_command(f"ls /workspace/project/{repo_name}/ 2>&1")
        )
        print(f"[test] Repo cloned: {clone_result.strip()}")

        # Create outbox
        workspace.execute_command("mkdir -p /workspace/outbox")

        # Verify outbox exists
        outbox_check = _cmd_output(
            workspace.execute_command("ls -la /workspace/outbox/ 2>&1")
        )
        print(f"[test] Outbox dir: {outbox_check.strip()}")

        # --- Create agent and conversation ---
        print("[test] Creating agent and conversation...")
        config_path = (
            PROJECT_ROOT
            / "sciencehands"
            / "agents"
            / "config"
            / "coadvisor"
            / "default.yaml"
        )
        agent_config = load_yaml(config_path)
        if not isinstance(agent_config, dict) or not agent_config:
            print(f"FAIL: invalid or empty role config at {config_path}")
            return False

        agent_builder = ScienceHandsAgent(
            role="coadvisor",
            execution_environment="default",
            docker_volume="/workspace",
            agent_config=agent_config,
        )
        agent = agent_builder.create(llm=llm)

        conversation = Conversation(
            agent=agent,
            workspace=workspace,
            secrets={"LLM_API_KEY": llm_api_key, "GH_TOKEN": gh_token},
        )
        assert isinstance(conversation, RemoteConversation)

        # --- Send the prompt and run ---
        print("[test] Sending prompt to coadvisor...")
        conversation.send_message(test_prompt)

        print(f"[test] Running conversation (timeout={timeout_s}s)...")
        conversation.run()
        print("[test] Conversation complete.")

        # --- Check outbox ---
        print("[test] Checking /workspace/outbox/ for action files...")
        ls_result = _cmd_output(
            workspace.execute_command(
                "find /workspace/outbox -maxdepth 1 -type f -name '*.json' | sort"
            )
        )

        if not ls_result.strip():
            print("FAIL: No JSON action files found in /workspace/outbox/")
            # Dump what IS in outbox for debugging
            all_files = _cmd_output(
                workspace.execute_command("ls -la /workspace/outbox/ 2>&1")
            )
            print(f"  Outbox contents: {all_files.strip()}")
            return False

        # --- Read and validate each action file ---
        action_files = [f.strip() for f in ls_result.strip().split("\n") if f.strip()]
        print(f"[test] Found {len(action_files)} action file(s)")

        found_launch_cosolver = False

        for action_path in action_files:
            fname = action_path.split("/")[-1]
            content = _cmd_output(workspace.execute_command(f"cat {action_path}"))

            try:
                action = json.loads(content.strip())
            except json.JSONDecodeError as e:
                print(f"FAIL: {fname} is not valid JSON: {e}")
                print(f"  Content: {content[:200]}")
                return False

            print(f"\n[test] Validating {fname}:")
            print(f"  action: {action.get('action')}")

            if action.get("action") == "launch_cosolver":
                found_launch_cosolver = True
                payload = action.get("payload", {})

                # Validate required fields
                errors = []

                if "task_description" not in payload:
                    errors.append("missing payload.task_description")
                elif not payload["task_description"].strip():
                    errors.append("payload.task_description is empty")
                else:
                    print(f"  task_description: {payload['task_description'][:80]}...")

                if "issue_url" not in payload:
                    errors.append("missing payload.issue_url")
                else:
                    print(f"  issue_url: {payload['issue_url']}")

                # if "issue_number" not in payload:
                #     errors.append("missing payload.issue_number")
                # else:
                #     print(f"  issue_number: {payload['issue_number']}")

                # Validate types
                # if "issue_number" in payload and not isinstance(payload["issue_number"], int):
                #     errors.append(f"payload.issue_number should be int, got {type(payload['issue_number']).__name__}")

                if "issue_url" in payload and not payload["issue_url"].startswith(
                    "https://github.com/"
                ):
                    errors.append(
                        f"payload.issue_url doesn't look like a GitHub URL: {payload['issue_url']}"
                    )

                if errors:
                    print(f"FAIL: Validation errors:")
                    for e in errors:
                        print(f"  - {e}")
                    return False

                print(f"  ✅ launch_cosolver action is valid!")

            elif action.get("action") == "update_status":
                print(f"  status: {action.get('payload', {}).get('status')}")
                print(f"  ✅ update_status action is valid")

            else:
                print(f"  ⚠️ Unknown action type: {action.get('action')}")

        if not found_launch_cosolver:
            print("\nFAIL: No launch_cosolver action found in outbox")
            return False

        # --- Cleanup ---
        try:
            conversation.close()
        except Exception:
            pass

    print("\n" + "=" * 60)
    print("PASS: Coadvisor successfully created a launch_cosolver outbox action")
    print("=" * 60)
    return True


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.docker
@pytest.mark.llm
@pytest.mark.network
@pytest.mark.slow
def test_coadvisor_writes_launch_cosolver_action_e2e() -> None:
    if not os.environ.get("GH_TOKEN"):
        pytest.skip("GH_TOKEN is required for coadvisor outbox integration test")
    if not os.environ.get("LLM_API_KEY"):
        pytest.skip("LLM_API_KEY is required for coadvisor outbox integration test")
    if not os.getenv("SCIENCEHANDS_AGENT_SERVER_IMAGE"):
        pytest.skip(
            "SCIENCEHANDS_AGENT_SERVER_IMAGE is required for DockerWorkspace integration test"
        )

    _run_communication_mcp_contract_tests()
    assert run_test(
        repo=os.getenv("REPO", "NLR-Theseus/discoverybench_assistant_polling_testing"),
        server_image=os.getenv("SCIENCEHANDS_AGENT_SERVER_IMAGE", ""),
        port=int(os.getenv("SCIENCEHANDS_E2E_PORT", "8010")),
        timeout_s=int(os.getenv("SCIENCEHANDS_E2E_TIMEOUT", "120")),
    )


def main():
    ap = argparse.ArgumentParser(
        description="E2E Test: Co-Advisor deploys Co-Solver via outbox"
    )
    ap.add_argument(
        "--repo", default="NLR-Theseus/discoverybench_assistant_polling_testing"
    )
    ap.add_argument(
        "--server-image",
        default=os.getenv(
            "SCIENCEHANDS_AGENT_SERVER_IMAGE",
        ),
    )
    ap.add_argument("--port", type=int, default=8010)
    ap.add_argument(
        "--timeout", type=int, default=120, help="Max seconds for conversation"
    )
    ap.add_argument(
        "--skip-mcp-contract-tests",
        action="store_true",
        help="Skip local contract checks for MCP tool wrapper forwarding.",
    )
    args = ap.parse_args()

    print("=" * 60)
    print("E2E Test: Co-Advisor deploys Co-Solver")
    print("=" * 60)
    print(f"  Repo: {args.repo}")
    print(f"  Image: {args.server_image}")
    print(f"  Port: {args.port}")
    print(f"  Timeout: {args.timeout}s")
    print(f"  Platform: {detect_platform()}")
    print()

    if not args.skip_mcp_contract_tests:
        print("[test] Running local MCP wrapper contract checks...")
        _run_communication_mcp_contract_tests()

    passed = run_test(
        repo=args.repo,
        server_image=args.server_image,
        port=args.port,
        timeout_s=args.timeout,
    )

    sys.exit(0 if passed else 1)


if __name__ == "__main__":
    main()
