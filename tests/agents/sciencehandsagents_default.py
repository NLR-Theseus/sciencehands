#!/usr/bin/env python3
"""
Test DockerWorkspace for ScienceHands agents.

This is a modified version of the sciencehandsagents_default test that uses DockerWorkspace
instead of a local workspace, allowing the agent to run in an isolated
Docker container with full environment isolation.

LLM_BASE_URL overrides the container-facing LiteLLM URL, including gateway IPs.

Features:
  - Isolated Docker container for agent execution
  - Environment variable injection
  - Git credentials configuration in container
  - MCP server configuration
  - Both stdout and file logging

"""

import argparse
from importlib.resources import files
import logging
import os
import subprocess
import sys
from datetime import datetime
from typing import Optional
import yaml
from pathlib import Path

from openhands.sdk import LLM, Conversation
from openhands.workspace import DockerWorkspace
from pydantic import SecretStr

from sciencehands.agents import ScienceHandsAgent
from sciencehands.openhands_utils import FileLoggingVisualizer

GH_TOKEN = os.getenv("GH_TOKEN")  # thes bot token
SCIENCEHANDS_AGENT_SERVER_IMAGE = os.getenv(
    "SCIENCEHANDS_AGENT_SERVER_IMAGE",
)
# This query is complex
# QUERY = "Consider the digraph with m^3 vertices ijk for 0 ≤ i, j, k < m, " \
#     "and three arcs from each vertex, namely to i+jk, ij+k, and ijk+, where i+ = (i+1) mod m. " \
#     "Try to find a general decomposition of the arcs into three directed m^3-cycles, for all m > 2."

# Simpler query
QUERY = "Is there a relationship between ice cream sales and temperature?"

REPO_URL = "https://github.com/NLR-Theseus/empty-project-repo"

# Configure logging
log_dir = "logs"
os.makedirs(log_dir, exist_ok=True)
timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
log_file = os.path.join(log_dir, f"solve_docker_{timestamp}.log")

# Set up logging with both file and console handlers
logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[
        logging.FileHandler(log_file),
        logging.StreamHandler(sys.stdout),
    ],
)
logging.getLogger("uvicorn").setLevel(logging.WARNING)
logging.getLogger("uvicorn.access").setLevel(logging.WARNING)

logger = logging.getLogger(__name__)
logger.info(f"Logging initialized. Log file: {log_file}")


def _detect_platform() -> str:
    """Detect CPU architecture for Docker platform specification."""
    import platform as py_platform

    machine = py_platform.machine().lower()
    if "arm" in machine or "aarch64" in machine:
        return "linux/arm64"
    return "linux/amd64"


def setup_container_git(workspace: DockerWorkspace, gh_token: str) -> None:
    """Configure Git credentials and identity in the container."""
    logger.info("Configuring Git in container...")

    commands = [
        "git config --global credential.helper store",
        f"echo 'https://x-access-token:{gh_token}@github.com' > ~/.git-credentials",
        "git config --global user.name 'ScienceHands Agent'",
        "git config --global user.email 'sciencehands@noreply.github.com'",
        f"echo 'export GH_TOKEN={gh_token}' >> ~/.bashrc",
        f"echo 'export GITHUB_TOKEN={gh_token}' >> ~/.bashrc",
        "sudo chmod 777 /workspace/ 2>&1 || true",
    ]
    # clone into NLR-Theseus/empty-project-repo in under /workspace/project_root
    commands += [f"git clone {REPO_URL} /workspace/project_root"]

    for cmd in commands:
        try:
            result = workspace.execute_command(cmd)
            logger.info(f"Git config: {cmd[:50]}... -> success")
        except Exception as e:
            logger.warning(f"Git config command failed: {cmd[:50]}... -> {e}")


def run_docker_agent_test(
    role: str,
    package_dir: str,
    initial_message: str,
    server_image: Optional[str] = None,
    host_port: int = 8010,
    dry_run: bool = False,
) -> None:
    """
    Run an OpenHands agent in a Docker container.

    Args:
        package_dir: Path to package directory on host machine
        initial_message: Initial message to send to agent
        server_image: Docker image for agent server (default: latest)
        host_port: Host port to bind agent server to
        dry_run: If True, set up container but don't run agent
    """
    repo_name = REPO_URL.split("/")[-1].replace(".git", "")
    repo_path_in_container = f"/workspace/project_root/{repo_name}"

    # Get credentials from environment
    gh_token = os.environ.get("GH_TOKEN", GH_TOKEN)
    if not gh_token:
        raise RuntimeError("GH_TOKEN environment variable not set")

    llm_api_key = os.environ.get("LLM_API_KEY", "sk-1234")
    llm_model = os.environ.get(
        "LLM_MODEL", "litellm_proxy/gpt-5-mini"
    )
    llm_base_url = os.environ.get("LLM_BASE_URL", "http://host.docker.internal:4000")

    if server_image is None:
        server_image = SCIENCEHANDS_AGENT_SERVER_IMAGE

    logger.info("=" * 100)
    logger.info("Docker Agent Test Configuration")
    logger.info("=" * 100)
    logger.info(f"Repository URL: {REPO_URL}")
    logger.info(f"Package Dir: {package_dir}")
    logger.info(f"Server Image: {server_image}")
    logger.info(f"Host Port: {host_port}")
    logger.info(f"LLM Model: {llm_model}")
    logger.info(f"LLM Base URL: {llm_base_url}")
    logger.info(f"Dry Run: {dry_run}")
    logger.info("=" * 100)

    # local_project_root = ensure_local_project_root(Path(project_root))
    os.environ["PROJECT_ROOT"] = "/workspace/project_root"
    logger.info(f"Set PROJECT_ROOT to {os.environ['PROJECT_ROOT']}")

    # Initialize LLM
    logger.info(f"Initializing LLM: {llm_model}")
    llm = LLM(
        model=llm_model,
        api_key=SecretStr(llm_api_key),
        base_url=llm_base_url,
    )
    logger.info("LLM initialized successfully")

    # Create DockerWorkspace
    logger.info(f"Creating DockerWorkspace with image: {server_image}")
    logger.info(f"Platform: {_detect_platform()}")
    package_dir_parent = Path(package_dir).parent
    mount_dir = f"{package_dir_parent}/thes_mcp:/workspace/thes_mcp"
    secrets_dir = f"{package_dir_parent}/secrets.env:/run/secrets/secrets.env"
    system_prompt_dir = (
        f"{package_dir}/agents/prompts/{role}:/workspace/agents/prompts/{role}"
    )
    shared_prompts_dir = (
        f"{package_dir}/agents/prompts/shared:/workspace/agents/prompts/shared"
    )
    skills_dir = f"{package_dir}/skills/{role}:/workspace/skills/{role}"
    with DockerWorkspace(
        working_dir=repo_path_in_container,
        server_image=server_image,
        host_port=host_port,
        platform=_detect_platform(),
        volumes=[mount_dir,
                 system_prompt_dir,
                 shared_prompts_dir,
                 secrets_dir,
                 skills_dir],
        detach_logs=False,
        read_timeout=1800
    ) as workspace:
        logger.info("DockerWorkspace created successfully")

        # Configure Git in container
        setup_container_git(workspace, gh_token)

        # Clone repo into /workspace/project/<repo_name> — the agent's working directory
        workspace.execute_command(
            f"git clone {REPO_URL} /workspace/project_root/{repo_name} 2>&1"
        )
        print(
            f"[runner] container /workspace/project_root/{repo_name} contents: {workspace.execute_command(f'ls /workspace/project_root/{repo_name}/ 2>&1')}"
        )
        print(
            f"[runner] git status: {workspace.execute_command(f'cd /workspace/project_root/{repo_name} && git status 2>&1')}"
        )

        logger.info(
            f"Using mounted project root in container: {repo_path_in_container}"
        )

        config_path = f"{package_dir}/agents/config/{role}/default.yaml"
        agent_config = (
            yaml.safe_load(Path(config_path).read_text(encoding="utf-8")) or {}
        )
        if not isinstance(agent_config, dict):
            raise RuntimeError(
                f"Invalid YAML config format in {config_path}; expected mapping"
            )

        # Build solve agent from the same role config path used by production launcher.
        builder = ScienceHandsAgent(
            role=role,
            execution_environment="default",
            docker_volume="/workspace",
            agent_config=agent_config,
        )
        mcp_config = builder.build_mcp_config()
        if mcp_config:
            servers = mcp_config.get("mcpServers", {})
            logger.info(f"MCP config created with servers: {list(servers.keys())}")

        if dry_run:
            logger.info("Dry run mode: stopping after container setup")
            return

        logger.info(
            f"Initializing agent using ScienceHandsAgent {role}/default.yaml and default (Docker) profile"
        )
        # This also launches the MCP server using the command specified in the config, which is set up to run in the container environment by default.
        agent = builder.create(llm=llm)
        logger.info("Agent initialized successfully")

        # Create visualizer that logs to file
        visualizer_log_file = log_file.replace(".log", "_agent_steps.log")
        visualizer = FileLoggingVisualizer(log_file=visualizer_log_file)

        # Create conversation
        logger.info(f"Creating conversation with workspace: {repo_path_in_container}")
        conversation = Conversation(
            agent=agent,
            workspace=workspace,
            visualizer=visualizer,
        )
        logger.info("Conversation created successfully")

        # Send initial message
        logger.info("=" * 100)
        logger.info("Sending initial message to agent...")
        logger.info("=" * 100)
        logger.info(f"Message: {initial_message[:200]}...")
        conversation.send_message(initial_message)

        # Run conversation
        logger.info("Starting agent conversation...")
        try:
            conversation.run()
            conversation.send_message("Continue with defaults.")
            conversation.run()
            logger.info("Agent conversation completed successfully")
        except Exception as e:
            logger.error(f"Agent conversation failed: {e}", exc_info=True)
            raise

        # Log final state
        logger.info("=" * 100)
        logger.info("Conversation completed")
        logger.info("=" * 100)
        logger.info(f"Number of events: {len(conversation.state.events)}")
        logger.info(f"Agent status: {conversation.state.execution_status}")


def main():
    """Main entry point for Docker SH agents test (Profile = default_no_docker)."""
    parser = argparse.ArgumentParser(
        description="Run ScienceHands agents in Docker container"
    )
    parser.add_argument(
        "--agent-role",
        type=str,
        default="cosolver",
        help="Agent role to test (default: cosolver)",
    )

    parser.add_argument(
        "--message",
        type=str,
        default=(QUERY),  # "Start with SPEC.md."
        help="Initial message to send to agent",
    )
    parser.add_argument(
        "--server-image",
        type=str,
        help="Docker image for agent server",
    )
    parser.add_argument(
        "--host-port",
        type=int,
        default=8010,
        help="Host port to bind agent server to",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Set up container but don't run agent",
    )

    args = parser.parse_args()
    package_dir = Path(str(files("sciencehands"))).resolve()

    try:
        run_docker_agent_test(
            role=args.agent_role,
            package_dir=package_dir,
            initial_message=args.message,
            server_image=args.server_image,
            host_port=args.host_port,
            dry_run=args.dry_run,
        )
    except Exception as e:
        logger.error(f"Test failed: {e}", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
