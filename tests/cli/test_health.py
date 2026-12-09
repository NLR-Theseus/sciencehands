"""Tests for the setup health check (`sciencehands init` / `sciencehands doctor`).

The in-container probe is exercised directly, against a local HTTP server and a
tiny stdio MCP server; the host side is exercised with a fake `docker`.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from sciencehands import health, health_probe, setup_wizard
from sciencehands import settings as st


@pytest.mark.parametrize(("tty", "no_color", "red"), [
    (True, "", True), (False, "", False), (True, "1", False),
])
def test_health_error_output(monkeypatch, tty, no_color, red):
    monkeypatch.setattr(sys.stdout, "isatty", lambda: tty)
    monkeypatch.setenv("NO_COLOR", no_color)
    text = "  [x] error:   LLM: unavailable"
    expected = f"\x1b[31m{text}\x1b[0m" if red else text
    assert health.Result("LLM", health.ERROR, "unavailable").line() == f"\n{expected}\n"
    assert health.Result("LLM", health.OK, "available").line() == "  [+] ok:      LLM: available"


# -- probe: LLM -------------------------------------------------------------------


@pytest.fixture
def proxy():
    """A stand-in LiteLLM proxy; set `.status` and `.body` for its next answer."""
    state = SimpleNamespace(status=200, body=b'{"choices": []}', requests=[])

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers["Content-Length"])
            state.requests.append((self.path, self.headers["Authorization"],
                                   json.loads(self.rfile.read(length))))
            self.send_response(state.status)
            self.end_headers()
            self.wfile.write(state.body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state.url = f"http://127.0.0.1:{server.server_port}/"
    yield state
    server.shutdown()


def test_llm_sends_one_small_request_to_the_proxy_model_name(proxy):
    result = health_probe.check_llm({
        "LLM_BASE_URL": proxy.url, "LLM_MODEL": "litellm_proxy/my-model",
        "LLM_API_KEY": "sk-test",
    })
    assert result["status"] == "ok"
    path, auth, body = proxy.requests[0]
    assert path == "/chat/completions"
    assert auth == "Bearer sk-test"
    assert body["model"] == "my-model"  # the proxy knows model_name, not the prefix
    assert body["max_tokens"] <= 16


def test_llm_rejection_names_the_setting_to_fix_and_quotes_the_proxy(proxy):
    proxy.status, proxy.body = 401, b'{"error": "bad key"}'
    result = health_probe.check_llm({"LLM_BASE_URL": proxy.url, "LLM_MODEL": "m"})
    assert result["status"] == "error"
    assert "HTTP 401" in result["detail"]
    assert "LLM_API_KEY" in result["detail"]
    assert "bad key" in result["detail"]


def test_llm_unreachable_explains_the_container_view_of_the_url():
    result = health_probe.check_llm({
        "LLM_BASE_URL": "http://127.0.0.1:9/", "LLM_MODEL": "m",
    })
    assert result["status"] == "error"
    assert "cannot reach" in result["detail"]
    assert "inside a container" in result["detail"]


def test_llm_without_settings_is_an_error():
    assert health_probe.check_llm({})["status"] == "error"


def test_installed_team_models_are_probed_once(tmp_path, monkeypatch, capsys, proxy):
    pkg = tmp_path
    (pkg / "_active_team.json").write_text(json.dumps({
        "role": "cosolver", "role_config": "active.yaml", "installed_identities": ["scientist"],
    }))
    configs = pkg / "agents/config"
    for role in ("coadvisor", "cosolver", "swe-agent"):
        (configs / role).mkdir(parents=True)
        (configs / role / "default.yaml").write_text("default: {model: litellm_proxy/base}")
    (configs / "cosolver/active.yaml").write_text(
        "default: {model: worker, condenser_model: summary}\n"
        "cosolver_subagents: [{model: child, condenser_model: summary}]\n"
    )
    (configs / "cosolver/scientist.yaml").write_text("model: specialist\ncondenser_model: base")
    (configs / "cosolver/inactive.yaml").write_text("model: unused")
    monkeypatch.setattr(health.paths, "PACKAGE_ROOT", pkg)
    docker = FakeDocker(run=_probe_answer())
    health.in_container({"LLM_MODEL": "base"}, "img", volumes=[], hpc_dir=None, run=docker)
    spec = json.loads(docker.calls[0][1]["env"][health_probe.SPEC_ENV])
    spec["mcp"] = []
    monkeypatch.setenv(health_probe.SPEC_ENV, json.dumps(spec))
    monkeypatch.setenv("LLM_BASE_URL", proxy.url)
    health_probe.main()
    expected = ["base", "worker", "summary", "child", "specialist"]
    assert [body["model"] for _, _, body in proxy.requests] == expected
    results = json.loads(capsys.readouterr().out.removeprefix(health_probe.MARKER))
    assert [r["name"] for r in results] == [f"LLM [{m}]" for m in expected]


# -- probe: MCP -------------------------------------------------------------------

FAKE_SERVER = r"""
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    if msg.get("method") == "initialize":
        print("not json: a stray log line", flush=True)
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {}}), flush=True)
    elif msg.get("method") == "tools/list":
        tools = [{"name": "a"}, {"name": "b"}]
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {"tools": tools}}), flush=True)
"""


def test_mcp_server_is_initialized_and_its_tools_counted():
    result = health_probe.check_mcp("fake", [sys.executable, "-c", FAKE_SERVER], timeout=20)
    assert result == {"name": "MCP server fake", "status": "ok",
                      "detail": "started and listed 2 tools"}


def test_mcp_server_that_dies_reports_its_exit_and_last_output():
    argv = [sys.executable, "-c", "import sys; sys.stderr.write('ImportError: no fastmcp\\n'); sys.exit(3)"]
    result = health_probe.check_mcp("broken", argv, timeout=20)
    assert result["status"] == "error"
    assert "exited with code 3" in result["detail"]
    assert "ImportError: no fastmcp" in result["detail"]


def test_mcp_server_that_never_answers_times_out():
    argv = [sys.executable, "-c", "import time; time.sleep(30)"]
    result = health_probe.check_mcp("silent", argv, timeout=1)
    assert result["status"] == "error"
    assert "no reply in 1s" in result["detail"]


def test_mcp_command_that_cannot_start():
    result = health_probe.check_mcp("missing", ["/no/such/binary"], timeout=5)
    assert result["status"] == "error"
    assert "could not start" in result["detail"]


HPC_FAKE_SERVER = r"""
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    if msg.get("method") == "initialize":
        print(json.dumps({"id": msg["id"], "result": {}}), flush=True)
    elif msg.get("method") == "tools/list":
        print(json.dumps({"id": msg["id"], "result": {"tools": [{"name": "hpc_user_info"}]}}), flush=True)
    elif msg.get("method") == "tools/call":
        assert msg["params"] == {"name": "hpc_user_info", "arguments": {}}
        data = {"success": True, "user": "example", "home": "/home/example"}
        print(json.dumps({"id": msg["id"], "result": {"structuredContent": data}}), flush=True)
"""


def test_hpc_smoke_calls_read_only_user_info():
    smoke = []
    result = health_probe.check_mcp(
        "hpc", [sys.executable, "-c", HPC_FAKE_SERVER], timeout=20, smoke=smoke,
    )
    assert result["status"] == "ok"
    assert smoke == [{"name": "HPC credentials", "status": "ok",
                      "detail": "hpc_user_info authenticated and queried the login node"}]


@pytest.mark.parametrize("response", [
    None,
    {"error": {"message": "secret should not be printed"}},
    {"result": {"isError": True}},
    {"result": {"structuredContent": {"success": False, "error": "secret"}}},
    {"result": {"structuredContent": {"success": True, "user": "", "home": "/home/test"}}},
    {"result": {"content": [{"type": "text", "text": "invalid"}]}},
])
def test_hpc_smoke_rejects_failures_without_printing_secrets(response):
    result = health_probe._hpc_smoke_result(response)
    assert result["status"] == "error"
    assert "secret" not in result["detail"]


def test_hpc_smoke_accepts_json_text_result():
    response = {"result": {"content": [{"type": "text", "text": json.dumps(
        {"data": {"success": True, "user": "test", "home": "/home/test"}}
    )}]}}
    assert health_probe._hpc_smoke_result(response)["status"] == "ok"


def test_probe_main_prints_one_marker_line(monkeypatch, capsys, proxy):
    monkeypatch.setenv(health_probe.SPEC_ENV, json.dumps({"llm": True, "mcp": []}))
    monkeypatch.setenv("LLM_BASE_URL", proxy.url)
    monkeypatch.setenv("LLM_MODEL", "m")
    health_probe.main()
    out = capsys.readouterr().out.strip().splitlines()
    assert len(out) == 1 and out[0].startswith(health_probe.MARKER)
    assert json.loads(out[0][len(health_probe.MARKER):])[0]["status"] == "ok"


# -- host: image ------------------------------------------------------------------


class FakeDocker:
    """Records docker calls; answers from a table keyed by the docker subcommand."""

    def __init__(self, **answers):
        self.calls = []
        self.answers = answers

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        if argv[0] == "git":
            return subprocess.CompletedProcess(argv, 0, f" {'a' * 40} {argv[-1]}\n", "")
        key = argv[1] if argv[1] != "image" else "inspect"
        code, out, err = self.answers.get(key, (0, "", ""))
        return subprocess.CompletedProcess(argv, code, out, err)


@pytest.mark.parametrize("line, expected, detail", [
    (f" {'a' * 40} thes_mcp/third_party/odr\n", health.OK, "initialized recursively"),
    (f"-{'a' * 40} thes_mcp/third_party/odr\n", health.WARNING, "not initialized recursively"),
    (f" {'a' * 40} thes_mcp/third_party/odr\n"
     f"-{'b' * 40} thes_mcp/third_party/odr/nested\n", health.WARNING, "odr/nested"),
    (f"+{'a' * 40} thes_mcp/third_party/odr\n", health.WARNING, "different commit"),
    (f"U{'a' * 40} thes_mcp/third_party/odr\n", health.ERROR, "merge conflicts"),
    ("", health.ERROR, "unexpected Git submodule status"),
])
def test_submodule_status_reports_recursive_state(tmp_path, line, expected, detail):
    (tmp_path / ".git").mkdir()

    def run(argv, **kwargs):
        assert argv[4:7] == ["status", "--recursive", "--"]
        return subprocess.CompletedProcess(argv, 0, line, "")

    result = health.submodule_checks(tmp_path, run=run)[0]
    assert result.status == expected
    assert detail in result.detail


def test_submodule_checks_skip_outside_a_checkout(tmp_path):
    assert [r.status for r in health.submodule_checks(tmp_path)] == [health.SKIPPED] * 2
    assert [r.status for r in health.submodule_checks(None)] == [health.SKIPPED] * 2


def test_submodule_checks_report_git_failure(tmp_path):
    (tmp_path / ".git").mkdir()

    def run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 1, "", "git failed")

    results = health.submodule_checks(tmp_path, run=run)
    assert all(r.status == health.ERROR and "git failed" in r.detail for r in results)


def test_submodule_checks_detect_real_uninitialized_nested_submodule(tmp_path):
    def git(root, *args):
        subprocess.run(
            ["git", "-C", str(root), "-c", "protocol.file.allow=always",
             "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
            check=True, capture_output=True, text=True,
        )

    def repo(name):
        root = tmp_path / name
        root.mkdir()
        git(root, "init", "-q")
        (root / "file").write_text(name)
        git(root, "add", "file")
        git(root, "commit", "-qm", "initial")
        return root

    nested, odr, contrib, main = (repo(name) for name in ("nested", "odr", "contrib", "main"))
    git(odr, "submodule", "add", "-q", str(nested), "nested")
    git(odr, "commit", "-qam", "add nested")
    git(main, "submodule", "add", "-q", str(odr), health.SUBMODULES[0][1])
    git(main, "submodule", "add", "-q", str(contrib), health.SUBMODULES[1][1])
    git(main, "commit", "-qam", "add submodules")
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "-q", str(main), str(clone))

    assert [r.status for r in health.submodule_checks(clone)] == [health.WARNING, health.WARNING]
    git(clone, "submodule", "update", "--init")
    results = health.submodule_checks(clone)
    assert results[0].status == health.WARNING
    assert "odr/nested" in results[0].detail
    assert results[1].status == health.OK
    git(clone, "submodule", "update", "--init", "--recursive")
    assert [r.status for r in health.submodule_checks(clone)] == [health.OK, health.OK]


def test_image_present_is_not_pulled():
    docker = FakeDocker(inspect=(0, "", ""))
    assert health.image("img:1", run=docker, say=lambda _: None).status == health.OK
    assert [c[0][1] for c in docker.calls] == ["image"]


def test_missing_image_is_pulled():
    docker = FakeDocker(inspect=(1, "", "No such image"), pull=(0, "", ""))
    said = []
    result = health.image("img:1", run=docker, say=said.append)
    assert result.status == health.OK and "pulled" in result.detail
    assert any("pulling img:1" in s for s in said)


def test_unpullable_image_says_how_to_fix_it():
    docker = FakeDocker(inspect=(1, "", ""), pull=(1, "", "x\ndenied: unauthorized"))
    result = health.image("ghcr.io/x/img:1", run=docker, say=lambda _: None)
    assert result.status == health.ERROR
    assert "denied: unauthorized" in result.detail
    assert "docker login" in result.detail


# -- host: in-container run -------------------------------------------------------


def _probe_answer(*results):
    return (0, "noise\n" + health_probe.MARKER + json.dumps(list(results)) + "\n", "")


ENV = {
    "LLM_MODEL": "litellm_proxy/m",
    "LLM_API_KEY": "sk-secret",
    "LLM_BASE_URL": "http://p/",
    "SCIENCEHANDS_TEAM_RENDER_APP_ID": "4089411",
}


def test_in_container_passes_secrets_by_name_not_value(tmp_path):
    docker = FakeDocker(run=_probe_answer(
        {"name": "LLM", "status": "ok", "detail": "fine"},
    ))
    results = health.in_container(ENV, "img:1", volumes=["/a:/b:ro"], hpc_dir=None, run=docker)
    argv, kwargs = docker.calls[0]
    assert "sk-secret" not in " ".join(argv)
    assert "-e" in argv and "LLM_API_KEY" in argv
    assert kwargs["env"]["LLM_API_KEY"] == "sk-secret"
    assert argv[-2:] == ["img:1", "-"]
    assert "/a:/b:ro" in argv
    assert kwargs["input"] == Path(health_probe.__file__).read_text()
    spec = json.loads(kwargs["env"][health_probe.SPEC_ENV])
    assert spec["llm"] is True
    assert [s["name"] for s in spec["mcp"]] == ["odr in agent-server image [img:1]"]
    assert [r.name for r in results] == ["LLM", "MCP server hpc", "HPC credentials"]
    assert results[1].status == health.SKIPPED


def test_installed_hpc_server_is_mounted_and_checked(tmp_path):
    docker = FakeDocker(run=_probe_answer())
    health.in_container(ENV, "img:1", volumes=[], hpc_dir=tmp_path, run=docker)
    argv, kwargs = docker.calls[0]
    assert f"{tmp_path.resolve()}:{health.CONTAINER_HPC_DIR}:ro" in argv
    spec = json.loads(kwargs["env"][health_probe.SPEC_ENV])
    assert [s["name"] for s in spec["mcp"]] == ["odr in agent-server image [img:1]", "hpc"]
    assert spec["mcp"][1]["hpc_smoke"] is False


def test_configured_hpc_enables_credential_probe(tmp_path):
    docker = FakeDocker(run=_probe_answer())
    health.in_container({**ENV, "HPC_BACKEND": "ssh"}, "img:1", volumes=[], hpc_dir=tmp_path, run=docker)
    spec = json.loads(docker.calls[0][1]["env"][health_probe.SPEC_ENV])
    assert spec["mcp"][1]["hpc_smoke"] is True


def test_health_stages_hpc_credentials_before_probe_and_removes_container(tmp_path, monkeypatch):
    key = tmp_path / "key.pem"
    key.write_text("test key")
    key.chmod(0o600)
    calls = []
    monkeypatch.setattr(health, "submodule_checks", lambda *args, **kwargs: [])
    monkeypatch.setattr(health, "hpc_host_check", lambda *args: health.Result("host", health.OK, "ok"))
    monkeypatch.setattr(health, "hpc_team_check", lambda *args: health.Result("team", health.OK, "ok"))

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        if argv[1] == "create":
            return subprocess.CompletedProcess(argv, 0, "health-id\n", "")
        if argv[1] == "exec" and "-u" in argv:
            assert isinstance(kwargs["input"], bytes)
        if argv[1] == "exec" and "-u" not in argv:
            return subprocess.CompletedProcess(argv, *_probe_answer(
                {"name": "HPC credentials", "status": "ok", "detail": "authenticated"},
            ))
        return subprocess.CompletedProcess(argv, 0, "", "")

    said = []
    failures = health.run_checks(
        {**ENV, "SCIENCEHANDS_AGENT_SERVER_IMAGE": "img:1", "HPC_BACKEND": "ssh"}, None,
        say=said.append, run=run, volumes=lambda _: ["/a:/b:ro"],
        copies=lambda: [(key, "/work/ssh/key.pem")], hpc_dir=lambda: tmp_path,
    )
    commands = [argv[1] for argv, _ in calls if argv[0] == "docker"]
    assert commands == ["image", "create", "start", "exec", "exec", "rm"]
    probe_argv, probe_kwargs = next(
        (argv, kwargs) for argv, kwargs in calls
        if argv[:3] == ["docker", "exec", "-i"] and "-u" not in argv
    )
    assert "sk-secret" not in " ".join(probe_argv)
    assert probe_kwargs["env"]["LLM_API_KEY"] == "sk-secret"
    assert any("HPC credentials: authenticated" in line for line in said)
    assert failures == 0


def test_credential_copy_failure_is_an_hpc_error_and_other_checks_still_run(tmp_path):
    key = tmp_path / "key.pem"
    key.write_text("test key")
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        if argv[1] == "create":
            return subprocess.CompletedProcess(argv, 0, "health-id\n", "")
        if argv[1] == "exec" and "-u" in argv:
            return subprocess.CompletedProcess(argv, 1, b"", b"copy denied")
        if argv[1] == "exec":
            return subprocess.CompletedProcess(argv, *_probe_answer(
                {"name": "LLM", "status": "ok", "detail": "answered"},
                {"name": "HPC credentials", "status": "error", "detail": "no key"},
            ))
        return subprocess.CompletedProcess(argv, 0, "", "")

    results = health.in_container(
        {**ENV, "HPC_BACKEND": "ssh"}, "img:1", volumes=[], hpc_dir=tmp_path,
        copies=[(key, "/work/ssh/key.pem")], run=run,
    )
    assert calls[-1] == ["docker", "rm", "-f", "health-id"]
    by_name = {r.name: r for r in results}
    assert by_name["LLM"].status == health.OK
    hpc = [r for r in results if r.name == "HPC credentials"]
    assert len(hpc) == 1 and hpc[0].status == health.ERROR
    assert "copy denied" in hpc[0].detail
    assert "Agent-server container" not in by_name


def test_container_setup_timeout_is_a_container_error_not_a_check_timeout(tmp_path):
    key = tmp_path / "key.pem"
    key.write_text("test key")
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        if argv[1] == "create":
            return subprocess.CompletedProcess(argv, 0, "health-id\n", "")
        if argv[1] == "start":
            raise subprocess.TimeoutExpired(argv, 120)
        return subprocess.CompletedProcess(argv, 0, "", "")

    results = health.in_container(
        {**ENV, "HPC_BACKEND": "ssh"}, "img:1", volumes=[], hpc_dir=tmp_path,
        copies=[(key, "/work/ssh/key.pem")], run=run,
    )
    assert calls[-1] == ["docker", "rm", "-f", "health-id"]
    errors = [r for r in results if r.status == health.ERROR]
    assert [r.name for r in errors] == ["Agent-server container"]
    assert "docker start did not finish in 120s" in errors[0].detail


@pytest.mark.parametrize("failure", [
    subprocess.CalledProcessError(1, ["docker", "rm"], stderr="daemon busy"),
    subprocess.TimeoutExpired(["docker", "rm"], 120),
])
def test_failed_container_cleanup_keeps_the_probe_results(tmp_path, failure):
    key = tmp_path / "key.pem"
    key.write_text("test key")

    def run(argv, **kwargs):
        if argv[1] == "create":
            return subprocess.CompletedProcess(argv, 0, "health-id\n", "")
        if argv[1] == "rm":
            # What check=True or a hang would produce.
            raise failure
        if argv[1] == "exec" and "-u" not in argv:
            return subprocess.CompletedProcess(argv, *_probe_answer({"name": "LLM", "status": "ok", "detail": "answered"}))
        return subprocess.CompletedProcess(argv, 0, "", "")

    results = health.in_container(
        {**ENV, "HPC_BACKEND": "ssh"}, "img:1", volumes=[], hpc_dir=tmp_path,
        copies=[(key, "/work/ssh/key.pem")], run=run,
    )
    assert {r.name: r.status for r in results}["LLM"] == health.OK
    assert all(r.status != health.ERROR for r in results)


@pytest.mark.docker
@pytest.mark.integration
@pytest.mark.skipif(not os.getenv("SCIENCEHANDS_AGENT_SERVER_IMAGE"), reason="agent image is required")
def test_live_health_probe_reads_copied_private_key(tmp_path):
    key = tmp_path / "key.pem"
    key.write_text("test key")
    key.chmod(0o600)
    server = r"""
import json, os, sys
path = "/tmp/sciencehands-health-test/key.pem"
assert open(path).read() == "test key"
assert os.stat(path).st_mode & 0o777 == 0o600
assert os.stat(path).st_uid == os.getuid()
for line in sys.stdin:
    msg = json.loads(line)
    if msg.get("method") == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {}}), flush=True)
    elif msg.get("method") == "tools/list":
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {"tools": []}}), flush=True)
"""
    spec = {"mcp": [{"name": "credentials", "argv": [health.PROBE_PYTHON, "-c", server]}]}
    done, copy_error = health._probe_with_credentials(
        os.environ["SCIENCEHANDS_AGENT_SERVER_IMAGE"], [],
        {health_probe.SPEC_ENV: json.dumps(spec)},
        [(key, "/tmp/sciencehands-health-test/key.pem")], run=subprocess.run,
    )
    assert copy_error is None
    line = next(line for line in done.stdout.splitlines() if line.startswith(health_probe.MARKER))
    result = json.loads(line[len(health_probe.MARKER):])
    assert result[0]["status"] == "ok", result


@pytest.mark.parametrize("extra", [
    {"SFAPI_KEY_PATH": "/home/me/.superfacility"}, {"HPC_BACKEND": "ssh"},
])
def test_configured_hpc_without_its_server_is_an_error(extra):
    docker = FakeDocker(run=_probe_answer())
    results = health.in_container({**ENV, **extra}, "img:1", volumes=[], hpc_dir=None, run=docker)
    assert health.hpc_host_check({**ENV, **extra}, None).status == health.ERROR
    assert [(r.name, r.status) for r in results] == [
        ("MCP server hpc", health.SKIPPED), ("HPC credentials", health.SKIPPED),
    ]


def test_default_hpc_backend_alone_does_not_count_as_configured():
    docker = FakeDocker(run=_probe_answer())
    results = health.in_container(
        {**ENV, "HPC_BACKEND": "sfapi"}, "img:1", volumes=[], hpc_dir=None, run=docker,
    )
    assert results[0].status == health.SKIPPED


def test_probe_that_cannot_run_reports_the_container_error():
    docker = FakeDocker(run=(125, "", "docker: invalid reference format"))
    results = health.in_container(ENV, "img:1", volumes=[], hpc_dir=None, run=docker)
    assert results[-1].status == health.ERROR
    assert "invalid reference format" in results[-1].detail


def test_hpc_server_dir_finds_a_team_install(tmp_path):
    package = tmp_path / "sciencehands"
    package.mkdir()
    assert health.hpc_server_dir(package) is None
    server = tmp_path / "thes_mcp" / "third_party" / "hpc"
    server.mkdir(parents=True)
    (server / "mcp_server.py").write_text("")
    assert health.hpc_server_dir(package) == server


def test_hpc_host_and_selected_team_are_checked_independently(tmp_path):
    teams = tmp_path / "third_party/sciencehands-awesome-contrib/agent_teams/default"
    teams.mkdir(parents=True)
    (teams / "team_config.yaml").write_text(
        "team: default\nvariations:\n  SH_DEFAULT_TEAM_1: {}\n"
        "mcp_servers:\n  - source: hpc\n    target: third_party/hpc\n"
    )
    package = tmp_path / "sciencehands"
    package.mkdir()
    env = {"SFAPI_KEY_PATH": "/missing"}
    assert health.hpc_host_check(env, None).status == health.ERROR
    assert health.hpc_team_check(env, tmp_path).status == health.ERROR
    active = {"team": "default", "variation_id": "SH_DEFAULT_TEAM_1"}
    (package / "_active_team.json").write_text(json.dumps(active))
    assert health.hpc_team_check(env, tmp_path).status == health.ERROR
    ownership = {**active, "installed_paths": ["thes_mcp/third_party/hpc"]}
    (package / ".sciencehands-awesome-contrib.json").write_text(json.dumps(ownership))
    assert health.hpc_team_check(env, tmp_path).status == health.OK
    server = tmp_path / "thes_mcp/third_party/hpc"
    assert str(server / "mcp_server.py") in health.hpc_host_check(env, server).detail
    active["variation_id"] = "SH_CFD_TEAM_0"
    (package / "_active_team.json").write_text(json.dumps(active))
    assert health.hpc_team_check(env, tmp_path).status == health.ERROR


def test_team_without_hpc_is_optional_unless_configured(tmp_path):
    team = tmp_path / "third_party/sciencehands-awesome-contrib/agent_teams/nohpc"
    team.mkdir(parents=True)
    (team / "team_config.yaml").write_text(
        "team: nohpc\nvariations:\n  NO_HPC: {}\nmcp_servers: []\n"
    )
    assert health.hpc_team_check({"SCIENCEHANDS_TEAM": "NO_HPC"}, tmp_path).status == health.SKIPPED
    assert health.hpc_team_check(
        {"SCIENCEHANDS_TEAM": "NO_HPC", "HPC_BACKEND": "ssh"}, tmp_path,
    ).status == health.ERROR


# -- host: GitHub permissions -----------------------------------------------------


def _get(status=200, body=None, scopes=None):
    headers = {} if scopes is None else {"X-OAuth-Scopes": scopes}

    def get(url, **kwargs):
        get.urls.append(url)
        return SimpleNamespace(status_code=status, json=lambda: body or {}, headers=headers)
    get.urls = []
    return get


def test_no_github_app_is_an_error():
    """A personal token is not supported; the check says how to get an App."""
    result = health.github_permissions({"GH_TOKEN": "t"}, "o/r", get=_get())
    assert result.status == health.ERROR
    assert "no GitHub App configured" in result.detail
    assert "github-app join" in result.detail


@pytest.mark.parametrize("status, lines, expected", [
    (1, ["  MISSING   issues: write"], health.ERROR),
    (0, ["  REMOVE    administration: write"], health.WARNING),
    (0, ["  Permissions: exactly what ScienceHands needs."], health.OK),
])
def test_app_permissions_reuse_github_app_check(monkeypatch, tmp_path, status, lines, expected):
    from sciencehands.app import github_app_check

    key = tmp_path / "key.pem"
    key.write_text("pem")
    seen = {}

    def run_check(**kwargs):
        seen.update(kwargs)
        for line in lines:
            kwargs["say"](line)
        return status

    monkeypatch.setattr(github_app_check, "run_check", run_check)
    env = {"SCIENCEHANDS_GH_APP_CLIENT_ID": "Iv1.x",
           "SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH": str(key)}
    result = health.github_permissions(env, "o/r", get=_get())
    assert result.status == expected
    assert seen["repo"] == "o/r" and seen["private_key_pem"] == "pem"
    if expected != health.OK:
        assert lines[0].strip() in result.detail


def test_team_renderer_app_id_must_not_be_blank():
    result = health.team_renderer_app_id({"SCIENCEHANDS_TEAM_RENDER_APP_ID": "  "})
    assert result.status == health.ERROR
    assert "SCIENCEHANDS_TEAM_RENDER_APP_ID is not set" in result.detail


def test_team_renderer_app_id_reports_configured_value():
    result = health.team_renderer_app_id({"SCIENCEHANDS_TEAM_RENDER_APP_ID": "4089411"})
    assert result.status == health.OK
    assert "4089411" in result.detail


# -- host: everything together ----------------------------------------------------


def test_run_checks_skips_in_container_checks_without_the_image():
    docker = FakeDocker(inspect=(1, "", ""), pull=(1, "", "not found"))
    said = []
    failures = health.run_checks(
        {**ENV, "SCIENCEHANDS_AGENT_SERVER_IMAGE": "img:1"}, None,
        say=said.append, run=docker, volumes=lambda _: [], hpc_dir=lambda: None,
    )
    assert failures == 1  # the image; GitHub is skipped without a repo
    text = "\n".join(said)
    assert "skipped: GitHub permissions" in text
    assert "skipped: LLM and MCP servers" in text
    assert text.index("Git submodule odr") < text.index("Agent-server image")


def test_run_checks_counts_failures_from_inside_the_container():
    image_ref = "ghcr.io/nlr-theseus/agent-server-source-theseus:0.1.0-alpha"
    docker = FakeDocker(inspect=(0, "", ""), run=_probe_answer(
        {"name": "LLM", "status": "error", "detail": "HTTP 401"},
        {"name": f"MCP server odr in agent-server image [{image_ref}]", "status": "ok",
         "detail": "started and listed 1 tools"},
    ))
    said = []
    failures = health.run_checks(
        {**ENV, "SCIENCEHANDS_AGENT_SERVER_IMAGE": image_ref}, None,
        say=said.append, run=docker, volumes=lambda _: [], hpc_dir=lambda: None,
    )
    assert failures == 1
    assert any("[x] error:" in s and "LLM: HTTP 401" in s for s in said)
    assert (
        "  [+] ok:      MCP server odr in agent-server image "
        "[ghcr.io/nlr-theseus/agent-server-source-theseus:0.1.0-alpha]: started and listed 1 tools"
    ) in said


def test_odr_failure_names_the_configured_image():
    image_ref = "ghcr.io/example/agent-server:custom"
    label = f"MCP server odr in agent-server image [{image_ref}]"
    docker = FakeDocker(run=_probe_answer(
        {"name": label, "status": "error", "detail": "could not start"},
    ))
    results = health.in_container(ENV, image_ref, volumes=[], hpc_dir=None, run=docker)
    assert results[0] == health.Result(label, health.ERROR, "could not start")
    spec = json.loads(docker.calls[0][1]["env"][health_probe.SPEC_ENV])
    assert spec["mcp"][0]["name"] == f"odr in agent-server image [{image_ref}]"


def test_credential_mount_problems_are_reported_not_raised():
    def volumes(_tmp):
        raise ValueError("CORPORATE_SSL_PATH must be an absolute path")

    said = []
    failures = health.run_checks(
        {**ENV, "SCIENCEHANDS_AGENT_SERVER_IMAGE": "img:1"}, None,
        say=said.append, run=FakeDocker(), volumes=volumes, hpc_dir=lambda: None,
    )
    assert failures == 1
    assert any("CORPORATE_SSL_PATH" in s for s in said)


# -- init and doctor wiring -------------------------------------------------------


@pytest.fixture
def app_settings(monkeypatch):
    for s in st.SETTINGS:
        for name in (s.name, *s.aliases):
            monkeypatch.delenv(name, raising=False)
    key = st.user_env_file().parent / "test-app.private-key.pem"
    key.parent.mkdir(parents=True, exist_ok=True)
    key.write_text("pem")
    key.chmod(0o600)
    st.update_env_file(st.user_env_file(), {
        "SCIENCEHANDS_GH_APP_CLIENT_ID": "Iv1.test",
        "SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH": str(key),
        "SCIENCEHANDS_APP_SLUG": "sciencehands-app",
    })
    return st.resolve()


def _quiet():
    said = []
    return setup_wizard.Prompter(ask=lambda _: "", ask_secret=lambda _: "", say=said.append), said


def test_check_setup_runs_health_after_github_access(app_settings):
    calls = []
    p, said = _quiet()
    ok = setup_wizard.check_setup(
        app_settings, "o/r", p,
        verify=lambda env, repo: calls.append("verify") or "access ok",
        health=lambda env, repo, say: calls.append(
            ("health", repo, env["SCIENCEHANDS_GH_APP_CLIENT_ID"])) or 0,
    )
    assert ok
    assert calls == ["verify", ("health", "o/r", "Iv1.test")]


def test_check_setup_fails_when_health_fails(app_settings):
    p, _ = _quiet()
    assert not setup_wizard.check_setup(
        app_settings, None, p, health=lambda env, repo, say: 2,
    )


def test_init_preparation_failure_still_runs_health(app_settings):
    p, _ = _quiet()
    calls = []
    assert not setup_wizard.check_setup(
        app_settings, None, p,
        prepare=lambda env, p: calls.append("prepare") or False,
        health=lambda env, repo, say: calls.append("health") or 0,
    )
    assert calls == ["prepare", "health"]


def test_settings_errors_skip_health(app_settings, monkeypatch):
    p, _ = _quiet()
    called = []
    assert not setup_wizard.check_setup(
        app_settings, "o/r", p,
        preflight=lambda **_: ["Docker is not running."],
        health=lambda *a, **k: called.append(1) or 0,
    )
    assert called == []


def test_failed_access_check_skips_health(app_settings):
    p, said = _quiet()
    called = []

    def verify(env, repo):
        raise RuntimeError("404")

    assert not setup_wizard.check_setup(
        app_settings, "o/r", p, verify=verify, health=lambda *a, **k: called.append(1) or 0,
    )
    assert called == []
    assert any("GitHub access check failed: 404" in s for s in said)


def test_doctor_and_skip_health_are_cli_options():
    parser_help = subprocess.run(
        [sys.executable, "-m", "sciencehands.cli", "help", "doctor"],
        capture_output=True, text=True,
    )
    assert parser_help.returncode == 0, parser_help.stderr
    assert "--repo" in parser_help.stdout
    init_help = subprocess.run(
        [sys.executable, "-m", "sciencehands.cli", "help", "init"],
        capture_output=True, text=True,
    )
    assert "--skip-health" in init_help.stdout
