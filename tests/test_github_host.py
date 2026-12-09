"""The configured GitHub host drives every derived URL (sciencehands/github_host.py)."""

import pytest

from sciencehands import github_host as gh


@pytest.fixture(autouse=True)
def _no_host_settings(monkeypatch):
    for name in ("SCIENCEHANDS_GITHUB_HOST", "GH_HOST", "GITHUB_API_BASE"):
        monkeypatch.delenv(name, raising=False)


def test_defaults_to_github_dot_com():
    assert gh.github_host() == "github.com"
    assert gh.is_dotcom()
    assert gh.api_base() == "https://api.github.com"
    assert gh.graphql_url() == "https://api.github.com/graphql"
    assert gh.web_url() == "https://github.com"
    assert gh.clone_url("o/r") == "https://github.com/o/r.git"
    assert gh.clone_url("o/r", "tok") == "https://x-access-token:tok@github.com/o/r.git"
    assert gh.credential_url("tok") == "https://x-access-token:tok@github.com"


def test_enterprise_server_endpoints(monkeypatch):
    monkeypatch.setenv("SCIENCEHANDS_GITHUB_HOST", "github.nlr.gov")
    assert gh.github_host() == "github.nlr.gov"
    assert not gh.is_dotcom()
    assert gh.api_base() == "https://github.nlr.gov/api/v3"
    assert gh.graphql_url() == "https://github.nlr.gov/api/graphql"
    assert gh.web_url() == "https://github.nlr.gov"
    assert gh.clone_url("o/r", "tok") == "https://x-access-token:tok@github.nlr.gov/o/r.git"
    assert gh.credential_url("tok") == "https://x-access-token:tok@github.nlr.gov"


def test_ghe_cloud_tenant_uses_api_subdomain():
    assert gh.api_base("acme.ghe.com") == "https://api.acme.ghe.com"
    assert gh.graphql_url("acme.ghe.com") == "https://api.acme.ghe.com/graphql"


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("github.com", "github.com"),
        ("GitHub.com", "github.com"),
        ("https://GitHub.NLR.gov/", "github.nlr.gov"),
        ("github.nlr.gov/", "github.nlr.gov"),
        ("api.github.com", "github.com"),
        ("api.acme.ghe.com", "acme.ghe.com"),
        ("", "github.com"),
        (None, "github.com"),
    ],
)
def test_normalize_host(raw, expected):
    assert gh.normalize_host(raw) == expected


def test_setting_wins_over_gh_host(monkeypatch):
    monkeypatch.setenv("GH_HOST", "github.nlr.gov")
    assert gh.github_host() == "github.nlr.gov"
    monkeypatch.setenv("SCIENCEHANDS_GITHUB_HOST", "acme.ghe.com")
    assert gh.github_host() == "acme.ghe.com"


def test_api_base_override_applies_only_to_the_configured_host(monkeypatch):
    monkeypatch.setenv("GITHUB_API_BASE", "https://ghe.example/custom/")
    assert gh.api_base() == "https://ghe.example/custom"
    # An explicit host asks for that host's conventional base, not the override.
    assert gh.api_base("github.com") == "https://api.github.com"


def test_graphql_url_for_rest_base():
    assert gh.graphql_url_for("https://api.github.com") == "https://api.github.com/graphql"
    assert gh.graphql_url_for("https://ghe.example/api/v3/") == "https://ghe.example/api/graphql"
    assert gh.graphql_url_for("https://api.acme.ghe.com") == "https://api.acme.ghe.com/graphql"


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://github.com/o/r", ("github.com", "o/r")),
        ("https://github.com/o/r.git", ("github.com", "o/r")),
        ("https://github.com/o/r/", ("github.com", "o/r")),
        ("https://x-access-token:ghs_abc@github.com/o/r.git", ("github.com", "o/r")),
        ("git@github.nlr.gov:Owner/Repo.git", ("github.nlr.gov", "Owner/Repo")),
        ("ssh://git@github.com/o/r.git", ("github.com", "o/r")),
        ("https://GitHub.NLR.gov/o/r", ("github.nlr.gov", "o/r")),
        ("o/r", None),
        ("not a url", None),
        ("", None),
    ],
)
def test_parse_repo_url(url, expected):
    assert gh.parse_repo_url(url) == expected


def test_repo_slug_accepts_slug_or_url():
    assert gh.repo_slug("o/r") == "o/r"
    assert gh.repo_slug("https://github.com/o/r.git") == "o/r"
    assert gh.repo_slug("git@github.com:o/r") == "o/r"
    assert gh.repo_slug("o") is None
    assert gh.repo_slug("a/b/c") is None


def test_gh_cli_env_on_github_dot_com_adds_nothing_host_related():
    assert gh.gh_cli_env("tok") == {"GH_TOKEN": "tok", "GITHUB_TOKEN": "tok"}
    assert gh.gh_cli_env(None) == {}


def test_gh_cli_env_off_github_dot_com_steers_gh_and_mirrors_the_token():
    env = gh.gh_cli_env("tok", "github.nlr.gov")
    assert env == {
        "GH_TOKEN": "tok",
        "GITHUB_TOKEN": "tok",
        "GH_HOST": "github.nlr.gov",
        "SCIENCEHANDS_GITHUB_HOST": "github.nlr.gov",
        "GH_ENTERPRISE_TOKEN": "tok",
        "GITHUB_ENTERPRISE_TOKEN": "tok",
    }
    # No token: still name the host, so gh does not default to github.com.
    assert gh.gh_cli_env(None, "github.nlr.gov") == {
        "GH_HOST": "github.nlr.gov",
        "SCIENCEHANDS_GITHUB_HOST": "github.nlr.gov",
    }


def test_gh_cli_env_on_github_dot_com_overrides_an_inherited_enterprise_gh_host(monkeypatch):
    """The setting wins over GH_HOST; gh must not quietly go to the other host."""
    monkeypatch.setenv("GH_HOST", "github.nlr.gov")
    monkeypatch.setenv("SCIENCEHANDS_GITHUB_HOST", "github.com")
    assert gh.gh_cli_env("tok") == {"GH_TOKEN": "tok", "GITHUB_TOKEN": "tok", "GH_HOST": "github.com"}
    # An inherited GH_HOST that already agrees is left alone.
    monkeypatch.setenv("GH_HOST", "github.com")
    assert gh.gh_cli_env(None) == {}


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://ghe.example:8443/o/r.git", ("ghe.example:8443", "o/r")),
        ("https://x-access-token:tok@ghe.example:8443/o/r", ("ghe.example:8443", "o/r")),
        # An ssh port is the ssh daemon's, not part of the web host.
        ("ssh://git@ghe.example:2222/o/r.git", ("ghe.example", "o/r")),
        ("https://github.com/o/r/extra", None),
    ],
)
def test_parse_repo_url_keeps_an_https_port(url, expected):
    assert gh.parse_repo_url(url) == expected


def test_gh_cli_env_replaces_a_url_form_gh_host(monkeypatch):
    """gh wants a bare hostname; GH_HOST=https://github.com/ would break it."""
    monkeypatch.setenv("GH_HOST", "https://github.com/")
    assert gh.github_host() == "github.com"
    assert gh.gh_cli_env(None) == {"GH_HOST": "github.com"}


# --- the daemon's --repo handling -------------------------------------------


def test_normalize_repo_arg_accepts_slug_and_same_host_urls():
    from sciencehands.app.app import normalize_repo_arg

    assert normalize_repo_arg("o/r") == "o/r"
    assert normalize_repo_arg(" o/r/ ") == "o/r"
    assert normalize_repo_arg("https://github.com/o/r.git") == "o/r"
    assert normalize_repo_arg("git@github.com:o/r.git") == "o/r"


def test_normalize_repo_arg_follows_the_configured_host(monkeypatch):
    from sciencehands.app.app import normalize_repo_arg

    monkeypatch.setenv("SCIENCEHANDS_GITHUB_HOST", "github.nlr.gov")
    assert normalize_repo_arg("https://github.nlr.gov/o/r") == "o/r"
    with pytest.raises(RuntimeError, match="SCIENCEHANDS_GITHUB_HOST=github.com"):
        normalize_repo_arg("https://github.com/o/r")


def test_normalize_repo_arg_refuses_a_url_on_another_host():
    from sciencehands.app.app import normalize_repo_arg

    with pytest.raises(RuntimeError, match="github.nlr.gov but this deployment talks to github.com"):
        normalize_repo_arg("https://github.nlr.gov/o/r")


@pytest.mark.parametrize("bad", ["", None, "o", "a/b/c", "https://github.com/", "https://github.com/o"])
def test_normalize_repo_arg_rejects_malformed_values(bad):
    from sciencehands.app.app import normalize_repo_arg

    with pytest.raises(RuntimeError, match="OWNER/REPO"):
        normalize_repo_arg(bad)


# --- the host-side gh CLI wrapper -------------------------------------------


def test_gh_wrapper_env_follows_the_host(monkeypatch):
    from sciencehands import github as ghmod

    seen = {}

    def fake_run(cmd, cwd=None, timeout=120, env=None, quiet=False):
        seen["cmd"], seen["env"] = cmd, env

    monkeypatch.setattr(ghmod, "run", fake_run)
    monkeypatch.setattr(ghmod, "load_github_token", lambda: "tok")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_stale_user_pat")
    monkeypatch.setenv("GH_TOKEN", "ghp_stale_user_pat")

    ghmod.gh(["pr", "list"])
    assert seen["cmd"][:2] == ["gh", "pr"]
    assert seen["env"]["GH_TOKEN"] == "tok"
    assert seen["env"]["GITHUB_TOKEN"] == "tok"
    assert "GH_HOST" not in seen["env"] and "GH_ENTERPRISE_TOKEN" not in seen["env"]

    monkeypatch.setenv("SCIENCEHANDS_GITHUB_HOST", "github.nlr.gov")
    ghmod.gh(["pr", "list"])
    assert seen["env"]["GH_HOST"] == "github.nlr.gov"
    assert seen["env"]["GH_ENTERPRISE_TOKEN"] == "tok"
    assert seen["env"]["GITHUB_ENTERPRISE_TOKEN"] == "tok"


# --- Long-run GHE regressions (real execution, no subprocess mocks) ---------


@pytest.mark.integration
@pytest.mark.network
def test_mcp_server_subprocess_reaches_configured_enterprise_host(
    monkeypatch, tmp_path,
):
    """Concern 1 (Real MCP server via OpenHands `create_mcp_tools` + local HTTP server):
    OpenHands spawns MCP server subprocesses (`coadvisor_delegation`, `cosolver`,
    `swe_agent`, `simulated_research_advisor`) using `mcp.client.stdio.get_default_environment()`,
    which strips `SCIENCEHANDS_GITHUB_HOST` and `GH_HOST`. Inside the container,
    `bash -lc` exits `~/.bashrc` at the non-interactive guard (`case $- in *i*) ;; *) return;; esac`)
    before reaching the exports appended by `base_runner.py`, and `settings.py`
    does not include `SCIENCEHANDS_GITHUB_HOST` in `agent_env_keys()` (`secrets.env`).

    Here we start a real local HTTP server acting as the enterprise GitHub instance,
    set `SCIENCEHANDS_GITHUB_HOST` and `GITHUB_API_BASE` in the parent environment,
    spawn the real `coadvisor_delegation` MCP server via OpenHands' `create_mcp_tools`,
    and invoke `post_issue_PR_comment` over stdio. The MCP server must send the
    comment POST to the configured enterprise server, not `https://api.github.com`.
    """
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from openhands.sdk.mcp import create_mcp_tools
    from openhands.sdk.mcp.definition import MCPToolAction
    from sciencehands import paths
    from sciencehands.app.gh_app_auth import write_token_file
    from sciencehands.common import load_yaml
    from sciencehands.github import GH_TOKEN_FILE_ENV
    from sciencehands.mcp_config import build_mcp_config_agent

    received_requests = []

    class EnterpriseAPIHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length).decode("utf-8")
            received_requests.append((self.path, body))
            self.send_response(201)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"id": 1}')

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), EnterpriseAPIHandler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()

    try:
        monkeypatch.setenv("SCIENCEHANDS_GITHUB_HOST", f"127.0.0.1:{port}")
        monkeypatch.setenv("GITHUB_API_BASE", f"http://127.0.0.1:{port}/api/v3")
        token_file = tmp_path / "gh_token"
        write_token_file(token_file, "ghs_test_token")

        cfg = load_yaml(paths.PACKAGE_ROOT / "agents" / "config" / "coadvisor" / "default.yaml")
        mcp_cfg = build_mcp_config_agent(
            cfg,
            "default_no_docker",
            project_root=str(paths.PACKAGE_ROOT.parent),
            package_root=str(paths.PACKAGE_ROOT),
        )
        mcp_cfg["mcpServers"]["coadvisor_delegation"].setdefault("env", {})[
            GH_TOKEN_FILE_ENV
        ] = str(token_file)
        with create_mcp_tools(mcp_cfg, timeout=30) as client:
            tool = next(t for t in client.tools if t.name == "post_issue_PR_comment")
            tool.executor(
                MCPToolAction(
                    data={
                        "issue_PR_url": f"http://127.0.0.1:{port}/owner/repo/issues/1",
                        "comment": "Heartbeat status update",
                    }
                ),
                None,
            )

        assert len(received_requests) == 1, (
            "Expected the spawned MCP server to POST the comment to the configured "
            "enterprise server, but it received 0 requests (the MCP server fell back "
            "to https://api.github.com because SCIENCEHANDS_GITHUB_HOST was lost)."
        )
    finally:
        server.shutdown()


@pytest.mark.integration
def test_submit_team_roster_passes_enterprise_host_and_token_to_real_gh(
    monkeypatch, tmp_path
):
    """Concern 2 (Real `git` + real `gh` CLI binary, no subprocess mocks):
    `submit_team_roster_and_plan_update` (called by the coadvisor on a periodic
    heartbeat) invokes `subprocess.run(["gh", "pr", "create", ...], env=env)`
    directly instead of `sciencehands.github.gh()`, and constructs `env` with only
    `GH_TOKEN` and `GITHUB_TOKEN` (not `gh_cli_env(token)`).

    When running against an enterprise host (`SCIENCEHANDS_GITHUB_HOST=ghe.invalid`)
    with a rotating App token file (`SCIENCEHANDS_GH_TOKEN_FILE`), the real `gh`
    CLI binary is never given `GH_HOST` or `GH_ENTERPRISE_TOKEN`, so `gh pr create`
    immediately rejects the repository remote as an unknown host ("none of the git
    remotes configured for this repository point to a known GitHub host") before
    even attempting a network connection.
    """
    import json
    import shutil
    import subprocess
    from sciencehands import github as ghmod
    from sciencehands.app.gh_app_auth import write_token_file
    from sciencehands.tools import team_management

    if not shutil.which("gh"):
        pytest.skip("requires the real `gh` CLI binary")

    remote = tmp_path / "remote.git"
    remote.mkdir()
    subprocess.run(
        ["git", "--git-dir", str(remote), "init", "--bare", "--initial-branch=main"],
        check=True,
        capture_output=True,
    )
    checkout = tmp_path / "project" / "repo"
    checkout.parent.mkdir(parents=True)
    subprocess.run(["git", "clone", str(remote), str(checkout)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(checkout), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(checkout), "config", "user.email", "t@e.com"], check=True)
    people = [{"id": "ScienceHands-Coadvisor", "personType": "AI", "advisorIds": []}]
    (checkout / "team.json").write_text(json.dumps(people))
    (checkout / "team_plan.md").write_text("Plan v1\n")
    subprocess.run(["git", "-C", str(checkout), "add", "."], check=True)
    subprocess.run(["git", "-C", str(checkout), "commit", "-m", "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(checkout), "push", "origin", "main"], check=True, capture_output=True)
    # Add a git remote matching the configured enterprise host so real `gh` can
    # resolve the target repository when `GH_HOST` and `GH_ENTERPRISE_TOKEN` are set.
    subprocess.run(
        ["git", "-C", str(checkout), "remote", "add", "ghe", "https://ghe.invalid/o/r.git"],
        check=True,
    )
    base_sha = subprocess.run(
        ["git", "-C", str(checkout), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    token_file = tmp_path / "gh_token"
    write_token_file(token_file, "ghs_rotated_hour_2_token")

    monkeypatch.setattr(team_management, "_PROJECT_DIR", tmp_path / "project")
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path / "gh_config"))
    monkeypatch.setenv("SCIENCEHANDS_GITHUB_HOST", "ghe.invalid")
    monkeypatch.setenv(ghmod.GH_TOKEN_FILE_ENV, str(token_file))
    monkeypatch.delenv("GH_HOST", raising=False)
    monkeypatch.delenv("GH_ENTERPRISE_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_ENTERPRISE_TOKEN", raising=False)

    res = team_management.submit_team_roster_and_plan_update(
        {
            "team_json": people,
            "team_plan_md": "Plan v2 after heartbeat\n",
            "change_summary": "Update plan",
            "base_commit": base_sha,
        }
    )

    # Because `submit_team_roster_and_plan_update` does not merge `gh_cli_env(token)`
    # into `env`, real `gh` fails with "none of the git remotes configured for this
    # repository point to a known GitHub host" instead of recognizing `ghe.invalid`.
    assert "point to a known GitHub host" not in res["message"], res["message"]
    assert "please use `gh auth login`" not in res["message"], res["message"]


@pytest.mark.integration
def test_gh_auth_login_if_needed_reads_rotating_token_file_with_real_gh(
    monkeypatch, tmp_path
):
    """Concern 3 (Real `gh` CLI binary, no subprocess mocks):
    `gh_auth_login_if_needed` (called during `task_intake`) reads
    `os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")` directly instead
    of calling `load_github_token()`.
    When the token lives in the rotating token file (`SCIENCEHANDS_GH_TOKEN_FILE`)
    and `os.environ` does not have a valid `GH_TOKEN`/`GITHUB_TOKEN` (or holds an
    expired startup snapshot), `gh_auth_login_if_needed` completely ignores the
    rotating token file and skips `gh auth login --with-token --hostname <host>`.
    """
    import shutil
    from sciencehands import github as ghmod
    from sciencehands.app.gh_app_auth import write_token_file

    if not shutil.which("gh"):
        pytest.skip("requires the real `gh` CLI binary")

    token_file = tmp_path / "gh_token"
    write_token_file(token_file, "ghs_fresh_rotated_token_hour_2")

    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path / "gh_config"))
    monkeypatch.setenv("SCIENCEHANDS_GITHUB_HOST", "ghe.invalid")
    monkeypatch.setenv(ghmod.GH_TOKEN_FILE_ENV, str(token_file))
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_ENTERPRISE_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_ENTERPRISE_TOKEN", raising=False)

    # Sanity check: `load_github_token()` finds the rotating token file.
    assert ghmod.load_github_token() == "ghs_fresh_rotated_token_hour_2"

    debug = []
    status = ghmod.gh_auth_login_if_needed(debug)

    # `gh_auth_login_if_needed` should attempt login using the token from
    # `load_github_token()`, rather than bailing out with `attempted=False` and
    # "No GITHUB_TOKEN/GH_TOKEN in environment".
    assert status["attempted"] is True, (
        f"gh_auth_login_if_needed ignored the rotating token file and skipped login: {status}"
    )
