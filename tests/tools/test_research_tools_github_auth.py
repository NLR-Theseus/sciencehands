from __future__ import annotations

import subprocess

from sciencehands import github
from sciencehands.tools import research_tools


def test_research_tools_gh_uses_shared_enterprise_auth(monkeypatch, tmp_path):
    seen = {}

    def fake_run(cmd, cwd=None, timeout=120, env=None, quiet=False):
        seen.update(cmd=cmd, cwd=cwd, env=env)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setenv("SCIENCEHANDS_GITHUB_HOST", "github.example")
    monkeypatch.setattr(github, "load_github_token", lambda: "pat-token")
    monkeypatch.setattr(github, "run", fake_run)

    result = research_tools._run_gh(tmp_path, ["pr", "view", "branch"])

    assert result.returncode == 0
    assert seen["cmd"] == ["gh", "pr", "view", "branch"]
    assert seen["cwd"] == str(tmp_path)
    assert seen["env"]["GH_HOST"] == "github.example"
    assert seen["env"]["GH_ENTERPRISE_TOKEN"] == "pat-token"
    assert seen["env"]["GITHUB_ENTERPRISE_TOKEN"] == "pat-token"
