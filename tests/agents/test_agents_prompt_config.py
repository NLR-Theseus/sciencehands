from __future__ import annotations

import asyncio
from copy import deepcopy
from pathlib import Path
import shlex

from fastmcp import Client, FastMCP
import pytest
from jinja2 import Environment, FileSystemLoader

import sciencehands.agents as agents_module
from sciencehands.agents import ScienceHandsAgent
from sciencehands.common import load_yaml
from sciencehands.mcp_config import (
    build_mcp_config_agent,
    build_mcp_config_subagent,
    mcp_root_for,
)


def test_sciencehands_agent_build_prompt_injects_security_policy_and_role_kwargs():
    cfg = {
        "role": "coadvisor",
        "default": {
            "system_prompt": {
                "kwargs": {"version_control_filename": "version_control.aa.j2"},
            }
        },
    }
    agent = ScienceHandsAgent(
        role="coadvisor",
        execution_environment="default",
        project_root="/workspace",
        agent_config=cfg,
    )
    prompt_path, kwargs = agent._build_prompt()
    assert prompt_path.endswith("/agents/prompts/coadvisor/system_prompt.aa.j2")
    assert kwargs["version_control_filename"].endswith(
        "/agents/prompts/shared/version_control.aa.j2"
    )
    assert kwargs["security_policy_filename"].endswith(
        "/agents/prompts/shared/security_policy.aa.j2"
    )


@pytest.mark.parametrize("leaf", [False, True])
@pytest.mark.parametrize("docker", [False, True])
def test_load_skills_supports_packs_and_leaf_directories(tmp_path, leaf, docker):
    skill_dir = tmp_path / "skills" / "hpc-run"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: hpc-run\ndescription: Run HPC jobs.\n---\nSubmit with sbatch.\n",
        encoding="utf-8",
    )
    (skill_dir / "references").mkdir()
    (skill_dir / "references" / "jobs.md").write_text("Job reference.\n", encoding="utf-8")
    container_root = Path("/workspace/overlay") if docker else tmp_path
    skills = agents_module._load_skills(
        skill_dir if leaf else skill_dir.parent, tmp_path, container_root
    )
    assert set(skills) == {"hpc-run"}
    skill = skills["hpc-run"]
    assert skill.source == str(container_root / "skills/hpc-run/SKILL.md")
    assert skill.resources.skill_root == str(container_root / "skills/hpc-run")


def test_coadvisor_accountability_prompt_varies_with_autonomous_mode():
    def render_prompt(autonomous_mode: bool) -> str:
        agent = ScienceHandsAgent(
            role="coadvisor",
            execution_environment="default",
            project_root="/workspace",
            agent_config={
                "role": "coadvisor",
                "autonomous_mode": autonomous_mode,
                "default": {
                    "system_prompt": {
                        "kwargs": {
                            "version_control_filename": "version_control.aa.j2",
                            "communication_filename": "communication.aa.j2",
                        }
                    }
                },
            },
        )
        prompt_path, kwargs = agent._build_prompt()
        template = Environment(loader=FileSystemLoader("/")).get_template(
            prompt_path.lstrip("/")
        )
        return template.render(**kwargs)

    standard_prompt = render_prompt(False)
    autonomous_prompt = render_prompt(True)

    standard_owner_statement = (
        "Every agent action is taken on behalf of a **human owner**"
    )
    assert standard_owner_statement in standard_prompt
    assert standard_owner_statement not in autonomous_prompt
    assert (
        "You are in an autonomous mode; you are responsible for coordinating and supervising the agent team."
        in autonomous_prompt
    )
    assert "human owner" in autonomous_prompt


def test_sciencehands_agent_resolves_identity_class_from_contributed_team_source(
    tmp_path: Path, monkeypatch
):
    package_root = tmp_path / "sciencehands"
    config_dir = package_root / "agents" / "config" / "cosolver"
    config_dir.mkdir(parents=True)
    (config_dir / "default.yaml").write_text("role: cosolver\n", encoding="utf-8")
    contrib_team = (
        tmp_path
        / "third_party"
        / "sciencehands-awesome-contrib"
        / "agent_teams"
        / "default"
    )
    (contrib_team / "configs").mkdir(parents=True)
    (contrib_team / "team_config.yaml").write_text(
        """
schema_version: 2
team: default
role: cosolver
role_config: configs/default_team.yaml
identity_classes:
  literature_agent:
    config: configs/literature_agent.yaml
    prompt: identity_classes/literature_agent.aa.j2
variations:
  SH_DEFAULT_TEAM_0:
    identities:
      - literature_agent
""".lstrip(),
        encoding="utf-8",
    )
    (contrib_team / "configs" / "literature_agent.yaml").write_text(
        """
identity_class: literature_agent
prompt: identity_classes/literature_agent.aa.j2
openhands_tools:
  - name: terminal
""".lstrip(),
        encoding="utf-8",
    )
    monkeypatch.setattr(agents_module, "files", lambda _package: package_root)

    agent = ScienceHandsAgent(
        role="cosolver",
        execution_environment="default",
        agent_config={"role": "cosolver", "default": {}},
        docker_volume="/tmp/sciencehands/sciencehands",
        identity_class="literature_agent",
    )

    assert agent.identity_overlay["identity_class"] == "literature_agent"
    assert agent.identity_overlay["prompt"] == "identity_classes/literature_agent.aa.j2"
    assert agent._build_tools() == [agents_module.Tool(name="terminal")]


@pytest.mark.parametrize(
    "package_root, mcp_root",
    [
        # Checkout overlay mounted: thes_mcp/ is its own mount.
        ("/workspace/sciencehands_overlay", "/workspace/sciencehands_mcp_overlay"),
        # The image's baked copy.
        ("/tmp/sciencehands/sciencehands", "/tmp/sciencehands/thes_mcp"),
        # No Docker: beside the checkout's package.
        ("/home/me/sciencehands/sciencehands", "/home/me/sciencehands/thes_mcp"),
        ("", ""),
    ],
)
def test_mcp_root_is_the_thes_mcp_dir_that_goes_with_the_package_root(package_root, mcp_root):
    assert mcp_root_for(package_root) == mcp_root


HPC_SERVER = {"command": "bash", "args": ["-lc", "python -u {mcp_root}/third_party/hpc/mcp_server.py"]}
OVERLAY_HPC = "python -u /workspace/sciencehands_mcp_overlay/third_party/hpc/mcp_server.py"


def test_mcp_root_is_substituted_in_role_and_subagent_servers():
    cfg = {"role": "cosolver", "default": {"mcpServers": {"hpc": HPC_SERVER}}}

    role = build_mcp_config_agent(
        cfg, execution_environment="default", package_root="/workspace/sciencehands_overlay"
    )
    sub = build_mcp_config_subagent(
        cfg, {"hpc": HPC_SERVER}, package_root="/workspace/sciencehands_overlay"
    )

    assert role["mcpServers"]["hpc"]["args"][1] == OVERLAY_HPC
    assert sub["mcpServers"]["hpc"]["args"][1] == OVERLAY_HPC


def test_mcp_root_is_substituted_in_identity_class_servers():
    agent = ScienceHandsAgent(
        role="cosolver",
        execution_environment="default",
        agent_config={"role": "cosolver", "default": {"mcpServers": {}}},
        docker_volume="/workspace/sciencehands_overlay",
    )
    agent.identity_overlay = {"mcpServers": {"hpc": HPC_SERVER}}

    assert agent._build_mcp()["mcpServers"]["hpc"]["args"][1] == OVERLAY_HPC


def test_build_mcp_config_agent_substitutes_placeholders_and_ablate_args():
    cfg = {
        "role": "coadvisor",
        "default": {
            "ablate": ["post_issue_PR_comment", "message_cosolver"],
            "mcpServers": {
                "comm": {
                    "command": "python",
                    "args": [
                        "{project_root}/sciencehands/tools/communication.py",
                        "{ablate_args}",
                    ],
                    "name": "{agent_name}",
                }
            },
        },
    }
    out = build_mcp_config_agent(
        cfg,
        execution_environment="default",
        project_root="/repo",
    )
    server = out["mcpServers"]["comm"]
    assert server["args"][0] == "/repo/sciencehands/tools/communication.py"
    assert (
        server["args"][1]
        == "--ablate post_issue_PR_comment,message_cosolver"
    )
    assert server["name"] == "Coadvisor"


def test_build_mcp_config_agent_empty_ablate_produces_empty_string():
    """When no tools are ablated, {ablate_args} expands to '' — not '--ablate '."""
    cfg = {
        "role": "cosolver",
        "default": {
            "mcpServers": {
                "comm": {
                    "command": "python",
                    "args": ["server.py", "{ablate_args}"],
                }
            },
        },
    }
    out = build_mcp_config_agent(
        cfg,
        execution_environment="default",
        project_root="/repo",
    )
    assert out["mcpServers"]["comm"]["args"][1] == ""


def test_build_mcp_config_agent_formats_secrets_env_path():
    cfg = {
        "role": "cosolver",
        "paths": {"secrets_env": "{project_root}/secrets.env"},
        "default": {
            "mcpServers": {
                "hpc": {
                    "command": "bash",
                    "args": ["-lc", "source {secrets_env}"],
                }
            },
        },
    }

    out = build_mcp_config_agent(cfg, "default", project_root="/repo")

    assert out["mcpServers"]["hpc"]["args"][1] == "source /repo/secrets.env"


def test_build_mcp_config_agent_single_string_ablate_treated_as_list():
    """A YAML scalar `ablate: tool_name` (loaded as str) must be wrapped
    into a one-element list so the resulting --ablate flag is well-formed."""
    cfg = {
        "role": "cosolver",
        "default": {
            "ablate": "post_issue_PR_comment",
            "mcpServers": {
                "comm": {
                    "command": "python",
                    "args": ["{ablate_args}"],
                }
            },
        },
    }
    out = build_mcp_config_agent(
        cfg,
        execution_environment="default",
        project_root="/repo",
    )
    assert out["mcpServers"]["comm"]["args"][0] == "--ablate post_issue_PR_comment"


@pytest.mark.parametrize("execution_environment", ["default", "default_no_docker"])
@pytest.mark.parametrize("mode", ["static", "dynamic"])
def test_coadvisor_profiles_ablate_heartbeat_unconditionally(execution_environment, mode):
    config_path = (
        Path(agents_module.__file__).parent / "agents/config/coadvisor/default.yaml"
    )
    cfg = load_yaml(config_path)
    cfg["heartbeat_mode"] = mode
    original = deepcopy(cfg)

    out = build_mcp_config_agent(cfg, execution_environment)

    assert cfg[execution_environment]["ablate"] == ["schedule_next_heartbeat"]
    launch_command = out["mcpServers"]["coadvisor_delegation"]["args"][-1]
    assert "--ablate schedule_next_heartbeat" in launch_command
    assert cfg == original


@pytest.mark.integration
@pytest.mark.parametrize("execution_environment", ["default", "default_no_docker"])
@pytest.mark.parametrize("mode", ["static", "dynamic"])
def test_coadvisor_profiles_exclude_heartbeat_from_mcp_tool_discovery(
    execution_environment, mode, monkeypatch
):
    from thes_mcp.coadvisor import delegation_mcp_server as server

    config_path = (
        Path(agents_module.__file__).parent / "agents/config/coadvisor/default.yaml"
    )
    cfg = load_yaml(config_path)
    cfg["heartbeat_mode"] = mode
    agent = ScienceHandsAgent(
        role="coadvisor",
        execution_environment=execution_environment,
        agent_config=cfg,
    )
    mcp_config = agent.build_mcp_config()
    launch_command = mcp_config["mcpServers"]["coadvisor_delegation"]["args"][-1]
    launch_args = shlex.split(launch_command)
    module_index = launch_args.index("thes_mcp.coadvisor.delegation_mcp_server")
    monkeypatch.setattr("sys.argv", ["server.py", *launch_args[module_index + 1 :]])
    monkeypatch.delenv("SCIENCEHANDS_ABLATE_TOOLS", raising=False)
    mcp = FastMCP("heartbeat-test")
    monkeypatch.setattr(server, "mcp", mcp)
    monkeypatch.setattr(mcp, "run", lambda: None)
    monkeypatch.setattr(server, "load_dotenv_into_environ", lambda _path: None)
    server.main()

    async def discover_tools():
        async with Client(mcp) as client:
            return {tool.name for tool in await client.list_tools()}

    tools = asyncio.run(discover_tools())
    expected = set(server.COADVISOR_TOOLS) - {"schedule_next_heartbeat"}
    assert tools == expected


def test_build_mcp_config_subagent_formats_direct_servers_without_mutation():
    servers = {
        "comm": {
            "command": "python",
            "args": [
                "{project_root}/server.py",
                "{workspace_root}/shared.py",
                "{secrets_env}",
                "{ablate_args}",
            ],
            "name": "{agent_name}",
        }
    }
    original = deepcopy(servers)

    out = build_mcp_config_subagent(
        agent_config={
            "role": "cosolver",
            "paths": {"secrets_env": "/repo/secrets.env"},
        },
        mcp_servers=servers,
        project_root="/repo/project",
    )

    assert out == {
        "mcpServers": {
            "comm": {
                "command": "python",
                "args": [
                    "/repo/project/server.py",
                    "/repo/shared.py",
                    "/repo/secrets.env",
                    "",
                ],
                "name": "Cosolver",
            }
        }
    }
    assert servers == original


def _mcp_cfg():
    return {
        "role": "coadvisor",
        "default": {
            "mcpServers": {
                "comm": {"command": "bash", "args": ["-lc", "python -m comm"]},
                "pinned": {"command": "python", "env": {"GH_HOST": "kept.example"}},
                "remote": {"url": "https://mcp.example/sse"},
            },
        },
    }


@pytest.fixture
def _clear_github_host(monkeypatch):
    for name in ("SCIENCEHANDS_GITHUB_HOST", "GH_HOST", "GITHUB_API_BASE"):
        monkeypatch.delenv(name, raising=False)


def test_mcp_servers_get_the_enterprise_host(monkeypatch, _clear_github_host):
    """The MCP SDK hands stdio servers a scrubbed env, so the host must be in `env`."""
    monkeypatch.setenv("SCIENCEHANDS_GITHUB_HOST", "github.nlr.gov")

    servers = build_mcp_config_agent(_mcp_cfg(), execution_environment="default")["mcpServers"]

    assert servers["comm"]["env"] == {
        "GH_HOST": "github.nlr.gov",
        "SCIENCEHANDS_GITHUB_HOST": "github.nlr.gov",
    }
    assert servers["pinned"]["env"]["GH_HOST"] == "kept.example"  # a server's own value wins
    assert "env" not in servers["remote"]  # not a subprocess
    assert not any("TOKEN" in k for s in servers.values() for k in s.get("env", {}))

    sub = build_mcp_config_subagent(
        {"role": "cosolver"}, {"comm": {"command": "python"}}
    )["mcpServers"]
    assert sub["comm"]["env"]["SCIENCEHANDS_GITHUB_HOST"] == "github.nlr.gov"


def test_mcp_servers_on_github_dot_com_are_unchanged(_clear_github_host):
    servers = build_mcp_config_agent(_mcp_cfg(), execution_environment="default")["mcpServers"]
    assert "env" not in servers["comm"]
    assert servers["pinned"]["env"] == {"GH_HOST": "kept.example"}


def test_mcp_servers_get_an_api_base_override(monkeypatch, _clear_github_host):
    monkeypatch.setenv("GITHUB_API_BASE", "https://ghe.example/custom")
    servers = build_mcp_config_agent(_mcp_cfg(), execution_environment="default")["mcpServers"]
    assert servers["comm"]["env"] == {"GITHUB_API_BASE": "https://ghe.example/custom"}
