import argparse
import logging
import os
import subprocess
import sys
from datetime import datetime
import yaml
from pathlib import Path
from openhands.sdk import LLM, Conversation
from openhands.sdk.subagent import get_factory_info

from sciencehands.openhands_utils import FileLoggingVisualizer
from sciencehands.agents import ScienceHandsAgent

# This query is complex
# QUERY = "Consider the digraph with m^3 vertices ijk for 0 ≤ i, j, k < m, " \
#     "and three arcs from each vertex, namely to i+jk, ij+k, and ijk+, where i+ = (i+1) mod m. " \
#     "Try to find a general decomposition of the arcs into three directed m^3-cycles, for all m > 2."

# Simpler query
QUERY = "Is there a relationship between ice cream sales and temperature?"

REPO_URL = "https://github.com/NLR-Theseus/empty-project-repo"
DEFAULT_PROJECT_ROOT = Path.cwd() / "workspace" / "empty-project-repo"

# Configure logging
log_dir = "logs"
os.makedirs(log_dir, exist_ok=True)
timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
log_file = os.path.join(log_dir, f"solve_{timestamp}.log")

# Set up logging with both file and console handlers
logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[logging.FileHandler(log_file), logging.StreamHandler(sys.stdout)],
)

logger = logging.getLogger(__name__)
logger.info(f"Logging initialized. Log file: {log_file}")


def ensure_local_project_root(project_root: Path) -> Path:
    """Clone or pull the empty-project repository into a local workspace path."""
    project_root = project_root.expanduser().resolve()
    project_root.parent.mkdir(parents=True, exist_ok=True)

    if (project_root / ".git").exists():
        logger.info(
            f"Repository already exists at {project_root}; pulling latest changes"
        )
        # The local repo may be left on a feature branch from a previous agent run
        # (with no upstream tracking), so a plain `git pull --ff-only` would fail.
        # Fetch from origin and fast-forward the remote's default branch explicitly.
        subprocess.run(
            ["git", "-C", str(project_root), "fetch", "origin"],
            check=True,
        )
        default_branch = (
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(project_root),
                    "symbolic-ref",
                    "--short",
                    "refs/remotes/origin/HEAD",
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            .stdout.strip()
            .removeprefix("origin/")
        )
        logger.info(
            f"Resetting default branch '{default_branch}' to origin/{default_branch}"
        )
        subprocess.run(
            ["git", "-C", str(project_root), "checkout", default_branch],
            check=True,
        )
        # Previous agent runs can leave local branches/commits (even a diverged
        # main with unrelated histories), so hard-reset to the remote to guarantee
        # a clean, up-to-date starting point for the test.
        subprocess.run(
            [
                "git",
                "-C",
                str(project_root),
                "reset",
                "--hard",
                f"origin/{default_branch}",
            ],
            check=True,
        )
    else:
        logger.info(f"Cloning {REPO_URL} into {project_root}")
        subprocess.run(["git", "clone", REPO_URL, str(project_root)], check=True)

    return project_root


## ARGUMENTS
parser = argparse.ArgumentParser(
    description="Run ScienceHands agents test (Profile = default_no_docker). Runs agent out of a custom git repo."
)
parser.add_argument(
    "--query",
    type=str,
    default=f"{QUERY}",
    help="the research question",
)
parser.add_argument(
    "--llm",
    type=str,
    default="litellm_proxy/gpt-5-mini",
    help="LLM model to use for the agent.",
)

parser.add_argument(
    "--agent-role",
    type=str,
    default="cosolver",
    help="the role of the agent to test, which corresponds to a YAML config file in sciencehands/agents/config/{role}/default.yaml",
)
parser.add_argument(
    "--project-root",
    type=str,
    default=str(DEFAULT_PROJECT_ROOT),
    help="Local path where empty-project-repo is cloned/pulled before running.",
)
parser.add_argument(
    "--dry-run",
    action="store_true",
    help="If set, will initialize the agent but not run the conversation.",
)
args = parser.parse_args()

project_root = ensure_local_project_root(Path(args.project_root))
args.project_root = str(project_root)

# export environment variables PROJECT_ROOT
#
os.environ["PROJECT_ROOT"] = args.project_root
logger.info(f"Set PROJECT_ROOT to {os.environ['PROJECT_ROOT']}")

logger.info(f"Initializing LLM with model: {args.llm}")
logger.info("LLM base_url: http://0.0.0.0:4000")
llm = LLM(
    model=args.llm,
    api_key="sk-1234",
    base_url="http://0.0.0.0:4000",
)
logger.info("LLM initialized successfully")

CONFIG = "default.yaml"
logger.info(f"Building agent from {args.agent_role}/{CONFIG} via ScienceHandsAgent")

config_path = f"{os.getcwd()}/sciencehands/agents/config/{args.agent_role}/default.yaml"
agent_config = yaml.safe_load(Path(config_path).read_text(encoding="utf-8")) or {}
if not isinstance(agent_config, dict):
    raise RuntimeError(f"Invalid YAML config format in {config_path}; expected mapping")

agent_builder = ScienceHandsAgent(
    role=args.agent_role,
    execution_environment="default_no_docker",
    project_root=os.environ["PROJECT_ROOT"],
    agent_config=agent_config,
)
agent = agent_builder.create(llm=llm)
logger.info("Agent initialized successfully")
if args.agent_role == "cosolver":
    logger.info(f"Registered subagents:\n{get_factory_info()}")

# change directory to project root
logger.info(f"Creating conversation with workspace: {args.project_root}")

# Create visualizer that logs to file
visualizer = FileLoggingVisualizer(
    log_file=log_file.replace(".log", "_agent_steps.log")
)

conversation = Conversation(
    agent=agent,
    workspace=args.project_root,
    visualizer=visualizer
)
# conversation = Conversation(agent=agent, workspace=cwd)

if args.dry_run:
    logger.info("Dry run specified; exiting after agent initialization.")
    sys.exit(0)
logger.info("=" * 100)
logger.info("Starting conversation...")
conversation.send_message(args.query)
# message = f"You are resuming a session. The research infrastructure is fully prepared. The statistical analysis workplan is ready to execute once the GitHub CLI extension issue is resolved or the blocking constraint is lifted. To resolve, Create regular GitHub issues instead of sub-issues for workplan tracking. Do not use github sub-issues."
# logger.info(f"Sending message: {message}")
# conversation.send_message(message)
logger.info("Running conversation...")
conversation.run()
logger.info("Conversation completed.")
