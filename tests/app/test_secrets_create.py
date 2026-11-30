from __future__ import annotations

import os
import subprocess
from pathlib import Path


def test_secrets_create_keeps_aws_exports_for_child_processes(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    script_path = repo_root / "secrets_create.sh"
    secrets_file = tmp_path / "secrets.env"
    aws_path = tmp_path / "aws"

    aws_path.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
if [[ "${1:-}" == "sts" && "${2:-}" == "get-caller-identity" ]]; then
  exit 0
fi
if [[ "${1:-}" == "configure" && "${2:-}" == "export-credentials" && "${3:-}" == "--profile" ]]; then
  cat <<'OUT'
export AWS_ACCESS_KEY_ID=AKIAFAKE
export AWS_SECRET_ACCESS_KEY=SECRETFAKE
export AWS_SESSION_TOKEN=TOKENFAKE
OUT
  exit 0
fi
printf 'unexpected aws args: %s\n' "$*" >&2
exit 1
""",
        encoding="utf-8",
    )
    aws_path.chmod(0o755)

    prompt_values = {
        "THE_AWS_PROFILE": "test-profile",
        "AWS_REGION_NAME": "us-east-1",
        "AWS_MODEL_ID": "model-id",
        "AZURE_OPENAI_KEY": "azure-key",
        "AZURE_OPENAI_ENDPOINT": "https://example.invalid/",
        "LITELLM_MASTER_KEY": "lite-key",
        "GITHUB_TOKEN_AGENT": "agent-token",
        "GITHUB_TOKEN": "user-token",
        "LANGSMITH_API_KEY": "langsmith-key",
        "FAST_LLM": "fast-llm",
        "SMART_LLM": "smart-llm",
        "EMBEDDING": "embedding-model",
        "TAVILY_API_KEY": "tavily-key",
    }
    prompts = "\n".join([*prompt_values.values(), ""])

    env = os.environ.copy()
    env["PATH"] = f"{tmp_path}:{env['PATH']}"
    env["SECRETS_FILE"] = str(secrets_file)
    subprocess.run(
        ["bash", str(script_path)],
        input=prompts,
        text=True,
        capture_output=True,
        env=env,
        check=True,
    )

    contents = secrets_file.read_text(encoding="utf-8")
    assert "export AWS_REGION=us-east-1" in contents
    assert "export AWS_MODEL_ID=model-id" in contents
    assert "export AWS_ACCESS_KEY_ID=AKIAFAKE" in contents
    assert "export AWS_SECRET_ACCESS_KEY=SECRETFAKE" in contents
    assert "export AWS_SESSION_TOKEN=TOKENFAKE" in contents

    child_env = subprocess.run(
        [
            "bash",
            "-lc",
            'source "$1" >/dev/null 2>&1; env',
            "_",
            str(secrets_file),
        ],
        text=True,
        capture_output=True,
        check=True,
    )
    assert "AWS_REGION=us-east-1" in child_env.stdout
    assert "AWS_MODEL_ID=model-id" in child_env.stdout
    assert "AWS_ACCESS_KEY_ID=AKIAFAKE" in child_env.stdout
    assert "AWS_SECRET_ACCESS_KEY=SECRETFAKE" in child_env.stdout
    assert "AWS_SESSION_TOKEN=TOKENFAKE" in child_env.stdout
    assert not secrets_file.with_suffix(".env.bak").exists()
