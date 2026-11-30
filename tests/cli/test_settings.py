"""Tests for sciencehands.settings — where `sciencehands start` gets its values.

The three settings-file paths are redirected into tmp by the autouse
`isolated_settings_files` fixture in conftest, so nothing here reads the
operator's real files. Most tests pass `environ` explicitly rather than touching
os.environ.
"""

from __future__ import annotations

import logging
import os
import stat
import subprocess
from pathlib import Path

import pytest

from sciencehands import settings as st


NUMERIC_SETTINGS = [s for s in st.SETTINGS if s.numeric_type is not None]


@pytest.mark.parametrize("setting", NUMERIC_SETTINGS, ids=lambda s: s.name)
@pytest.mark.parametrize("value", ["-1", "-inf", "nan", "NaN", "bad", "1_000", "١", "1e9999"])
def test_numeric_settings_reject_invalid_values(setting, value):
    with pytest.raises(ValueError, match=setting.name):
        st.parse_numeric(setting.name, value)


@pytest.mark.parametrize("setting", NUMERIC_SETTINGS, ids=lambda s: s.name)
def test_numeric_setting_boundaries(setting):
    minimum = setting.minimum
    if setting.exclusive_minimum:
        with pytest.raises(ValueError, match=setting.name):
            st.parse_numeric(setting.name, str(minimum))
        assert st.parse_numeric(setting.name, "0.001") == 0.001
    else:
        assert st.parse_numeric(setting.name, str(minimum)) == minimum
        with pytest.raises(ValueError, match=setting.name):
            st.parse_numeric(setting.name, str(minimum - 1))
    if setting.maximum is not None:
        assert st.parse_numeric(setting.name, str(setting.maximum)) == setting.maximum
        with pytest.raises(ValueError, match=setting.name):
            st.parse_numeric(setting.name, str(setting.maximum + 1))
    if setting.default is not None:
        st.parse_numeric(setting.name, setting.default)
    if setting.numeric_type == "int":
        for value in ["1.0", "1e3", "1.5", "inf"]:
            with pytest.raises(ValueError, match=setting.name):
                st.parse_numeric(setting.name, value)
    elif setting.allow_infinity:
        assert st.parse_numeric(setting.name, "inf") == float("inf")
    else:
        with pytest.raises(ValueError, match=setting.name):
            st.parse_numeric(setting.name, "inf")


@pytest.mark.parametrize("source", ["shell", "user", "secrets", "env-file"])
def test_numeric_check_reports_source_and_all_errors(files, tmp_path, source):
    invalid = {
        "SCIENCEHANDS_AGENT_SERVER_PORT": "65535",
        "SCIENCEHANDS_CONDENSER_MAX_SIZE_OVERRIDE": "6",
        "SCIENCEHANDS_RUN_TIMEOUT_SECONDS": "0",
    }
    environ = {}
    env_file = None
    text = "".join(f"{name}={value}\n" for name, value in invalid.items())
    if source == "shell":
        environ = invalid
    elif source == "user":
        files.write(files.user, text)
    elif source == "secrets":
        files.write(files.secrets, text)
    else:
        env_file = files.write(tmp_path / "numeric.env", text)
    res = st.resolve(env_file=env_file, environ=environ)
    errors, _ = st.check(res)
    assert all(any(name in error for error in errors) for name in invalid)
    with pytest.raises(ValueError):
        st.launch_env(res, environ={})


@pytest.mark.parametrize("marker", [None, "", "SCIENCEHANDS_RUN_TIMEOUT_SECONDS"])
def test_runner_environment_rejects_invalid_numeric_values(files, marker):
    files.write(files.user, "SCIENCEHANDS_RUN_TIMEOUT_SECONDS=0\n")
    environ = {"SCIENCEHANDS_RUN_TIMEOUT_SECONDS": "0"}
    if marker is not None:
        environ[st.SHELL_PINNED_ENV] = marker
    with pytest.raises(ValueError, match="SCIENCEHANDS_RUN_TIMEOUT_SECONDS"):
        st.runner_env(["SCIENCEHANDS_RUN_TIMEOUT_SECONDS"], environ)


def test_numeric_write_rejected_without_modifying_file(files):
    files.write(files.user, "SCIENCEHANDS_AGENT_SERVER_PORT=8010\n")
    before = files.user.read_text()
    with pytest.raises(ValueError, match="SCIENCEHANDS_AGENT_SERVER_PORT"):
        st.update_env_file(files.user, {"SCIENCEHANDS_AGENT_SERVER_PORT": "0"})
    assert files.user.read_text() == before


def test_numeric_apply_does_not_block_control_settings(files):
    files.write(
        files.user,
        "SCIENCEHANDS_CONDENSER_MAX_SIZE_OVERRIDE=invalid\n"
        "SCIENCEHANDS_SESSION_REGISTRY=/from/file.json\n",
    )
    environ = {"EXISTING": "unchanged"}

    st.apply_to_environ(st.resolve(environ={}), environ)

    assert environ["EXISTING"] == "unchanged"
    assert environ["SCIENCEHANDS_CONDENSER_MAX_SIZE_OVERRIDE"] == "invalid"
    assert environ["SCIENCEHANDS_SESSION_REGISTRY"] == "/from/file.json"


def test_numeric_env_uses_declared_defaults_and_rejects_invalid_input(monkeypatch):
    monkeypatch.delenv("REQUEST_TIMEOUT", raising=False)
    assert st.numeric_env("REQUEST_TIMEOUT") == 15
    monkeypatch.setenv("REQUEST_TIMEOUT", "nan")
    with pytest.raises(ValueError, match="REQUEST_TIMEOUT"):
        st.numeric_env("REQUEST_TIMEOUT")


@pytest.mark.parametrize("value", ["nan", "0", "-1", "inf"])
def test_direct_daemon_rejects_invalid_http_timeout(monkeypatch, value):
    from sciencehands.app import app

    monkeypatch.setenv("REQUEST_TIMEOUT", value)
    monkeypatch.setattr("sys.argv", ["sciencehands-app"])
    with pytest.raises(SystemExit) as exc:
        app.main()
    assert exc.value.code == 2


@pytest.mark.parametrize("value", ["nan", "0", "-1", "inf"])
def test_daemon_cli_rejects_invalid_http_timeout(monkeypatch, value):
    from sciencehands.app import app

    monkeypatch.setenv("REQUEST_TIMEOUT", "15")
    monkeypatch.setattr("sys.argv", ["sciencehands-app", f"--timeout={value}"])
    with pytest.raises(SystemExit) as exc:
        app.main()
    assert exc.value.code == 2


@pytest.fixture
def files(isolated_settings_files: Path):
    isolated_settings_files.mkdir(parents=True, exist_ok=True)

    class Files:
        user = st.user_env_file()
        secrets = st.secrets_env_file()
        litellm = st.litellm_config_path()

        @staticmethod
        def write(path: Path, text: str, mode: int = 0o600) -> Path:
            path.write_text(text)
            path.chmod(mode)
            return path

    return Files


def test_user_settings_file_uses_dotenv_name(monkeypatch, tmp_path):
    monkeypatch.undo()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    assert st.user_env_file() == tmp_path / "sciencehands" / ".env"


# ---- precedence ------------------------------------------------------------


def test_shell_beats_files_and_user_beats_secrets_env_beats_defaults(files):
    files.write(files.user, "LLM_MODEL=user\nLLM_BASE_URL=http://user/\nLLM_API_KEY=sk-user\n")
    files.write(files.secrets, "export LLM_MODEL=secrets\nexport LLM_API_KEY=sk-secrets\nexport GH_TOKEN=ghp_secrets\n")

    res = st.resolve(environ={"LLM_BASE_URL": "http://shell/"})

    assert res.values["LLM_BASE_URL"].value == "http://shell/"
    assert res.values["LLM_BASE_URL"].source == "shell"
    assert res.values["LLM_MODEL"].value == "user"
    assert res.values["LLM_API_KEY"].value == "sk-user"
    assert res.values["GH_TOKEN"].source == "secrets.env"
    assert res.values["SCIENCEHANDS_AGENT_SERVER_PORT"] == st.Resolved("8010", "default")


def test_env_file_outranks_user(files, tmp_path):
    files.write(files.user, "LLM_MODEL=user\n")
    extra = files.write(tmp_path / "extra.env", "LLM_MODEL=extra\n")

    res = st.resolve(env_file=extra, environ={})

    assert res.values["LLM_MODEL"].value == "extra"
    assert [label for label, _ in res.files] == ["--env-file", "user", "secrets.env"]


def test_resolution_does_not_depend_on_the_working_directory(files, tmp_path, monkeypatch):
    """No settings source is relative to cwd, so the same command resolves the same
    wherever it is run from. A `.sciencehands.env` beside you is now just a file."""
    files.write(files.user, "LLM_MODEL=user\n")
    stray = tmp_path / "cwd"
    stray.mkdir()
    (stray / ".sciencehands.env").write_text("LLM_MODEL=stray\n")

    monkeypatch.chdir(stray)
    from_stray = st.resolve(environ={})
    monkeypatch.chdir(tmp_path)
    from_elsewhere = st.resolve(environ={})

    assert from_stray.values["LLM_MODEL"].value == "user"
    assert from_stray.values["LLM_MODEL"] == from_elsewhere.values["LLM_MODEL"]
    assert [label for label, _ in from_stray.files] == ["user", "secrets.env"]


def test_a_missing_env_file_is_reported_not_ignored(files, tmp_path):
    res = st.resolve(env_file=tmp_path / "nope.env", environ={})
    assert any("nope.env does not exist" in w for w in res.warnings)


def test_an_empty_value_is_unset_at_every_layer(files):
    """A copied secrets template is full of `KEY=` lines; they must not blank defaults."""
    files.write(files.user, "GH_TOKEN=ghp_from_file\n")
    files.write(files.secrets, "export LLM_MODEL=\nexport LLM_BASE_URL=\n")

    res = st.resolve(environ={"GH_TOKEN": ""})

    assert res.values["GH_TOKEN"].value == "ghp_from_file"
    assert res.values["LLM_MODEL"].source.startswith("first model in")
    assert res.values["LLM_BASE_URL"].source == "default"


def test_github_token_is_used_only_once_gh_token_is_unset_everywhere(files):
    files.write(files.secrets, "export GITHUB_TOKEN=ghp_from_secrets_env\n")
    res = st.resolve(environ={})
    assert res.values["GH_TOKEN"] == st.Resolved("ghp_from_secrets_env", "secrets.env (as GITHUB_TOKEN)")

    # A stale GITHUB_TOKEN in the shell must not outrank a GH_TOKEN set on purpose.
    files.write(files.user, "GH_TOKEN=ghp_chosen\n")
    res = st.resolve(environ={"GITHUB_TOKEN": "ghp_stale"})
    assert res.values["GH_TOKEN"].value == "ghp_chosen"


# ---- secrets.env -----------------------------------------------------------


def test_host_only_secrets_in_secrets_env_are_reported_and_not_applied(files):
    files.write(
        files.secrets,
        "export GH_TOKEN=ghp_agent_safe\n"
        "export HUMAN_ADVISOR_GH_TOKEN=ghp_host_only\n"
        "export SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN=ghp_admin\n",
    )

    res = st.resolve(environ={})

    assert res.values["GH_TOKEN"].value == "ghp_agent_safe"
    assert "HUMAN_ADVISOR_GH_TOKEN" not in res.values
    assert "SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN" not in res.values
    (warning,) = [w for w in res.warnings if "mounted into every agent container" in w]
    assert "HUMAN_ADVISOR_GH_TOKEN" in warning
    assert "SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN" in warning


def test_secrets_env_contributes_no_undeclared_keys(files):
    files.write(files.secrets, "export AWS_REGION=us-west-2\nexport TAVILY_API_KEY=tvly\n")
    res = st.resolve(environ={})
    assert res.extras == {}


def test_shell_isms_in_secrets_env_are_quiet_but_flagged_in_a_settings_file(files, caplog):
    files.write(files.secrets, "export GH_TOKEN=ghp_x\nunset AWS_SESSION_TOKEN\n")
    files.write(files.user, "LLM_MODEL=ok\nif [ -n x ]; then\n")

    with caplog.at_level(logging.WARNING):
        res = st.resolve(environ={})

    assert res.values["GH_TOKEN"].value == "ghp_x"
    assert not [r for r in caplog.records if r.name.startswith("dotenv")]
    (warning,) = [w for w in res.warnings if "could not read" in w]
    assert "line(s) 2" in warning and str(files.user.name) in warning


# ---- files -----------------------------------------------------------------


def test_export_prefixed_and_quoted_lines_are_read(files):
    files.write(files.user, "export LLM_MODEL=\"quoted model\"\nexport LLM_API_KEY='sk-single'\n")
    res = st.resolve(environ={})
    assert res.values["LLM_MODEL"].value == "quoted model"
    assert res.values["LLM_API_KEY"].value == "sk-single"


def test_quoting_follows_the_shell_single_quotes_are_literal(files, monkeypatch):
    monkeypatch.setenv("SH_TEST_USER", "ada")
    files.write(
        files.user,
        "LLM_API_KEY='sk-${SH_TEST_USER}'\n"
        'LLM_MODEL="model-${SH_TEST_USER}"\n'
        "LLM_BASE_URL=http://${SH_TEST_HOST:-localhost}:4000/\n"
        "GH_TOKEN=${LLM_MODEL}-derived\n",
    )

    res = st.resolve(environ={})

    assert res.values["LLM_API_KEY"].value == "sk-${SH_TEST_USER}"
    assert res.values["LLM_MODEL"].value == "model-ada"
    assert res.values["LLM_BASE_URL"].value == "http://localhost:4000/"
    assert res.values["GH_TOKEN"].value == "model-ada-derived"  # earlier lines count


def test_path_settings_expand_home_and_variables(files, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SH_TEST_BASE", "/opt/sh")
    files.write(files.user, "SCIENCEHANDS_RUN_ROOT=~/runs\nSCIENCEHANDS_CONTROL_DIR=$SH_TEST_BASE/control\n")

    res = st.resolve(environ={})

    assert res.values["SCIENCEHANDS_RUN_ROOT"].value == str(tmp_path / "runs")
    assert res.values["SCIENCEHANDS_CONTROL_DIR"].value == "/opt/sh/control"
    assert res.values["LLM_MODEL"].value.startswith("litellm_proxy/")  # not a path: untouched


def test_unknown_keys_pass_through_and_near_misses_are_named(files):
    files.write(files.user, "SCIENCEHANDS_APP_SLGU=typo\nSCIENCEHANDS_TAG=alex\n")

    res = st.resolve(environ={})

    assert res.extras["SCIENCEHANDS_TAG"].value == "alex"
    assert any("did you mean SCIENCEHANDS_APP_SLUG" in w for w in res.warnings)
    assert not any("SCIENCEHANDS_TAG" in w for w in res.warnings)


def test_real_daemon_vars_are_not_called_typos(files):
    """SCIENCEHANDS_TAG scores 0.91 against SCIENCEHANDS_TEAM — above the 0.85 cutoff — so
    declaring the team setting made the resolver tell anyone setting the tag that they had
    misspelled it. Daemon flags with env defaults are legitimate, not typos."""
    import difflib

    assert difflib.SequenceMatcher(None, "SCIENCEHANDS_TAG", "SCIENCEHANDS_TEAM").ratio() > 0.85
    files.write(files.user, "SCIENCEHANDS_TAG=alex\nSCIENCEHANDS_MENTION=@alex\nSTATE_PATH=/s.json\n")

    res = st.resolve(environ={})

    assert res.warnings == []
    assert res.extras["SCIENCEHANDS_TAG"].value == "alex"   # still passed to the daemon
    # A real typo is still caught.
    files.write(files.user, "SCIENCEHANDS_TEMA=SH_CFD_TEAM_0\n")
    assert any("did you mean SCIENCEHANDS_TEAM" in w for w in st.resolve(environ={}).warnings)


def test_a_readable_file_is_flagged_only_when_it_holds_secrets(files):
    files.write(files.user, "LLM_MODEL=x\n", mode=0o644)
    assert not any("readable by other users" in w for w in st.resolve(environ={}).warnings)

    files.write(files.user, "LLM_MODEL=x\nGH_TOKEN=ghp_x\n", mode=0o644)
    assert any("readable by other users" in w for w in st.resolve(environ={}).warnings)


# ---- which model, per developer ---------------------------------------------
# There is no model this app requires: everyone edits their own litellm/config.yaml,
# and a model the local proxy does not serve is a 400 deep inside an agent run.


def _models(files, *names) -> None:
    files.write(files.litellm, "model_list:\n" + "".join(f"  - model_name: {n}\n" for n in names))


def test_llm_model_defaults_to_the_first_model_the_proxy_config_serves(files):
    _models(files, "gpt-5.4", "claude-sonnet-4-6")

    res = st.resolve(environ={})

    assert res.values["LLM_MODEL"].value == "litellm_proxy/gpt-5.4"
    assert res.values["LLM_MODEL"].source == f"first model in {st.display_path(files.litellm)}"
    assert res.litellm_models == ["gpt-5.4", "claude-sonnet-4-6"]


def test_a_model_the_config_does_not_serve_is_an_error_naming_the_ones_it_does(files):
    """The reported failure: claude-sonnet-4-6 pinned, a proxy config without it."""
    _models(files, "gpt-5-mini", "gpt-5.4")

    errors, _ = _check({**_app(), "LLM_MODEL": "litellm_proxy/claude-sonnet-4-6"})

    (error,) = [e for e in errors if "LLM_MODEL" in e]
    assert "does not serve 'claude-sonnet-4-6'" in error
    assert "It serves: gpt-5-mini, gpt-5.4." in error


def test_a_model_the_config_does_serve_passes(files):
    _models(files, "gpt-5-mini", "claude-sonnet-4-6")
    errors, warnings = _check({**_app(), "LLM_MODEL": "litellm_proxy/claude-sonnet-4-6"})
    assert errors == [] and warnings == []


def test_a_model_that_does_not_go_through_the_proxy_is_left_alone(files):
    """`anthropic/…` talks to the vendor directly, so the proxy's list says nothing."""
    _models(files, "gpt-5-mini")
    errors, warnings = _check({**_app(), "LLM_MODEL": "anthropic/claude-sonnet-4-6"})
    assert errors == [] and warnings == []


def test_with_no_readable_config_an_unset_model_is_an_error_that_says_what_to_do(files):
    files.litellm.unlink()

    errors, _ = _check(_app())

    (error,) = [e for e in errors if "LLM_MODEL" in e]
    assert "LLM_MODEL is not set" in error
    assert "litellm_proxy/<model_name>" in error and "SCIENCEHANDS_LITELLM_CONFIG" in error


def test_with_no_readable_config_a_set_model_is_a_warning_not_an_error(files):
    files.litellm.unlink()

    errors, warnings = _check({**_app(), "LLM_MODEL": "litellm_proxy/anything"})

    assert errors == []
    assert any("was not checked against what your proxy serves" in w for w in warnings)


def test_the_proxy_config_location_can_come_from_a_settings_file(files, tmp_path, monkeypatch):
    monkeypatch.setenv("SH_TEST_HOME", str(tmp_path))
    elsewhere = tmp_path / "other-litellm.yaml"
    elsewhere.write_text("model_list:\n  - model_name: only-this-one\n")
    files.write(files.user, "SCIENCEHANDS_LITELLM_CONFIG=$SH_TEST_HOME/other-litellm.yaml\n")

    res = st.resolve(environ={})

    assert res.litellm_config == elsewhere
    assert res.values["LLM_MODEL"].value == "litellm_proxy/only-this-one"


@pytest.mark.parametrize("body, expected", [
    ("model_list:\n  - model_name: a\n  - model_name: b\n", ["a", "b"]),
    ("model_list:\n  - model_name: b\n  - model_name: a\n", ["b", "a"]),      # order kept
    ("model_list:\n  - model_name: '  spaced  '\n", ["spaced"]),
    ("model_list:\n  - model_name: ''\n  - model_name: a\n", ["a"]),          # blanks skipped
    ("model_list:\n  - just-a-string\n  - model_name: a\n", ["a"]),           # odd entries skipped
    ("model_list: []\n", []),
    ("general_settings:\n  master_key: x\n", []),                             # no model_list
    ("just a string, not a mapping\n", []),
    ("model_list:\n  - model_name: [unclosed\n", []),                          # malformed YAML
    ("", []),
])
def test_reading_a_proxy_config_is_forgiving(files, body, expected):
    files.write(files.litellm, body)
    assert st.litellm_model_names(files.litellm) == expected


def test_a_missing_proxy_config_reads_as_no_models(tmp_path):
    assert st.litellm_model_names(tmp_path / "nope.yaml") == []


def test_the_suite_never_reads_this_checkout_s_own_proxy_config(files):
    """Everyone's litellm/config.yaml differs — one developer's lists no
    claude-sonnet-4-6, which is how the hardcoded default was found. Results must not
    depend on whose machine runs the tests."""
    assert st.PROJECT_ROOT not in st.litellm_config_path().parents


# ---- check -----------------------------------------------------------------


def _check(environ):
    return st.check(st.resolve(environ=environ))


def _app():
    """A configured GitHub App, which every setup needs."""
    key = st.user_env_file().parent / "test-app.private-key.pem"
    key.parent.mkdir(parents=True, exist_ok=True)
    key.write_text("pem")
    key.chmod(0o600)
    return {"SCIENCEHANDS_GH_APP_CLIENT_ID": "Iv1.test",
            "SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH": str(key),
            "SCIENCEHANDS_APP_SLUG": "sciencehands-app"}


def test_no_github_app_is_an_error_and_says_how_to_get_one(files):
    errors, _ = _check({})
    assert any("no GitHub App configured" in e and "github-app join" in e for e in errors)


def test_a_personal_token_alone_is_not_enough(files):
    """Agents always act as a GitHub App; a personal token is not a way to run."""
    errors, _ = _check({"GH_TOKEN": "ghp_x"})
    assert any("no GitHub App configured" in e for e in errors)


def test_half_configured_app_auth_names_the_missing_half(files):
    errors, _ = _check({"SCIENCEHANDS_GH_APP_CLIENT_ID": "Iv23x"})
    assert any("SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH is not set" in e for e in errors)


def test_app_auth_checks_the_key_file_and_the_slug(files, tmp_path):
    missing = {"SCIENCEHANDS_GH_APP_CLIENT_ID": "Iv23x",
               "SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH": str(tmp_path / "gone.pem")}
    errors, _ = _check(missing)
    assert any("no such file" in e for e in errors)

    key = tmp_path / "key.pem"
    key.write_text("pem")
    key.chmod(0o644)
    errors, warnings = _check({**missing, "SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH": str(key)})
    assert len(errors) == 1 and "SCIENCEHANDS_APP_SLUG is not set" in errors[0]
    assert any("chmod 600" in w for w in warnings)


def test_a_non_numeric_port_is_an_error(files):
    errors, _ = _check({**_app(), "SCIENCEHANDS_AGENT_SERVER_PORT": "80x0"})
    assert any("SCIENCEHANDS_AGENT_SERVER_PORT must be integer" in e for e in errors)


# ---- what gets exported ----------------------------------------------------


def test_launch_env_exports_defaults_extras_and_replaces_a_stale_github_token(files):
    files.write(files.user, "SCIENCEHANDS_TAG=alex\n")
    environ = {"GH_TOKEN": "ghp_chosen", "GITHUB_TOKEN": "ghp_stale", "PATH": "/bin"}

    env = st.launch_env(st.resolve(environ=environ), environ)

    assert env["GITHUB_TOKEN"] == "ghp_chosen"
    assert env["LLM_MODEL"] == "litellm_proxy/gpt-5-mini"  # first model the proxy serves
    assert env["SCIENCEHANDS_TAG"] == "alex"
    assert env["PATH"] == "/bin"


def test_apply_to_environ_fills_from_files_but_not_from_defaults(files):
    files.write(files.user, "SCIENCEHANDS_SESSION_REGISTRY=/from/file.json\nLLM_MODEL=file-model\n")
    environ = {"LLM_MODEL": "shell-model"}

    st.apply_to_environ(st.resolve(environ=environ), environ)

    assert environ["SCIENCEHANDS_SESSION_REGISTRY"] == "/from/file.json"
    assert environ["LLM_MODEL"] == "shell-model"
    assert "SCIENCEHANDS_AGENT_SERVER_PORT" not in environ


def test_mask_never_shows_a_short_secret_and_trims_a_long_one():
    assert st.mask("sk-1234") == "****"
    assert st.mask("ghp_abcdefghijklmnopqrstuvwxyz") == "ghp_…wxyz"
    assert st.mask("") == ""


# ---- runner forwarding -------------------------------------------------------


def test_the_advisor_token_is_forwarded_only_to_the_advisor():
    assert "HUMAN_ADVISOR_GH_TOKEN" in st.runner_env_keys("simulated_research_advisor")
    assert "HUMAN_ADVISOR_GH_TOKEN" not in st.runner_env_keys("coadvisor")
    assert "HUMAN_ADVISOR_GH_TOKEN" not in st.runner_env_keys("cosolver")


def test_daemon_only_secrets_are_never_forwarded_to_runners():
    for role in ("coadvisor", "cosolver", "swe-agent", "simulated_research_advisor"):
        keys = st.runner_env_keys(role)
        assert "SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN" not in keys
        assert "SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH" not in keys


# ---- drift guards ------------------------------------------------------------


def test_every_declared_setting_is_read_somewhere():
    """A setting nothing reads is a dead line people will dutifully fill in —
    `LANGSMITH_API_KEY` in run_app.sh was one. The team scaffold's install.sh
    counts as a reader: it consumes the runner label from its environment.
    HPC settings are consumed by the externally installed HPC MCP server."""
    root = Path(st.__file__).resolve().parent
    own = {"settings.py", "setup_wizard.py", "launch.py", "cli.py"}
    corpus = "\n".join(
        p.read_text(errors="ignore")
        for pattern in ("*.py", "*.sh")
        for p in root.rglob(pattern)
        if p.name not in own
    )
    hpc_agent_settings = {
        "HPC_BACKEND", "SFAPI_SYSTEM", "SFAPI_CLIENT_ID", "NERSC_ACCOUNT",
        "NERSC_PARTITION", "NERSC_CONSTRAINT", "NERSC_QOS",
    }
    assert all(st.BY_NAME[name].agent for name in hpc_agent_settings)
    unread = [s.name for s in st.SETTINGS if s.name not in corpus and s.name not in hpc_agent_settings]
    assert unread == []


def test_path_defaults_agree_with_the_fallbacks_in_the_code_that_reads_them(monkeypatch):
    for name in ("SCIENCEHANDS_RUN_ROOT", "SCIENCEHANDS_CONTROL_DIR",
                 "SCIENCEHANDS_SESSION_REGISTRY", "SCIENCEHANDS_AUTH_DIR"):
        monkeypatch.delenv(name, raising=False)
    from sciencehands import github
    from sciencehands.app import control, session_manager

    def default(name):
        return st.expand_value(st.BY_NAME[name], st.BY_NAME[name].default)

    assert default("SCIENCEHANDS_RUN_ROOT") == str(session_manager.run_root())
    assert default("SCIENCEHANDS_CONTROL_DIR") == str(control.control_dir())
    # Per repo, worked out by the daemon: no default to agree with here.
    assert st.resolve(environ={}).get("SCIENCEHANDS_SESSION_REGISTRY") == ""
    assert default("SCIENCEHANDS_AUTH_DIR") == os.path.expanduser(github.DEFAULT_HOST_AUTH_DIR)


# ---- writing -----------------------------------------------------------------


def test_update_env_file_edits_in_place_and_keeps_everything_else(tmp_path):
    path = tmp_path / "env"
    path.write_text(
        "# my notes\n"
        "export LLM_MODEL=old\n"
        "SCIENCEHANDS_APP_SLUG='sciencehands-app'\n"
        "SCIENCEHANDS_TAG=alex\n"
    )

    st.update_env_file(path, {"LLM_MODEL": "new", "SCIENCEHANDS_APP_SLUG": None, "GH_TOKEN": "ghp_x"})

    assert path.read_text().splitlines() == [
        "# my notes",
        "export LLM_MODEL='new'",
        "SCIENCEHANDS_TAG=alex",
        "GH_TOKEN='ghp_x'",
    ]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_a_new_settings_file_and_its_directory_are_private(tmp_path):
    path = tmp_path / "fresh" / "sciencehands" / "env"
    st.update_env_file(path, {"GH_TOKEN": "ghp_x"})
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_written_values_read_back_literally_in_python_and_in_bash(tmp_path):
    """A `$` in a token must survive both `sciencehands start` and `source`."""
    path = tmp_path / "env"
    value = "tok$HOME${USER}end"
    st.update_env_file(path, {"GH_TOKEN": value})

    assert st.read_env_file(path)["GH_TOKEN"] == value
    out = subprocess.run(
        ["bash", "-c", 'set -a; . "$1"; printf %s "$GH_TOKEN"', "_", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout
    assert out == value


def test_values_that_cannot_be_quoted_safely_are_refused(tmp_path):
    with pytest.raises(ValueError, match="single quote"):
        st.update_env_file(tmp_path / "env", {"LLM_MODEL": "it's"})
    assert not (tmp_path / "env").exists()


# ---- an error a settings file cannot fix has to say so ---------------------
#
# `start` offers `init` when settings are wrong, and `init` writes a file. A value
# exported in the shell outranks every file, so without this the wizard runs,
# reports success, and the identical error comes back with nothing explaining why.


def test_an_unserved_model_from_the_shell_says_a_file_cannot_fix_it(files):
    files.write(files.litellm, "model_list:\n  - model_name: claude-haiku-4-5\n")

    res = st.resolve(environ={"LLM_MODEL": "litellm_proxy/haiku-4-5"})
    errors, _ = st.check(res)

    joined = " ".join(errors)
    assert st.SHELL_OVERRIDE_HINT in joined
    assert "unset LLM_MODEL" in joined


def test_an_unserved_model_from_a_file_names_that_file_instead(files):
    files.write(files.litellm, "model_list:\n  - model_name: claude-haiku-4-5\n")
    files.write(files.user, "LLM_MODEL=litellm_proxy/haiku-4-5\n")

    res = st.resolve(environ={})
    errors, _ = st.check(res)

    joined = " ".join(errors)
    assert st.SHELL_OVERRIDE_HINT not in joined, "init CAN fix a file"
    assert "It comes from" in joined


def test_a_near_miss_model_is_suggested(files):
    """The actual typo: haiku-4-5 for claude-haiku-4-5."""
    files.write(files.litellm, "model_list:\n  - model_name: claude-haiku-4-5\n")

    res = st.resolve(environ={"LLM_MODEL": "litellm_proxy/haiku-4-5"})
    errors, _ = st.check(res)

    assert "Did you mean litellm_proxy/claude-haiku-4-5?" in " ".join(errors)


def test_no_suggestion_when_nothing_is_close(files):
    files.write(files.litellm, "model_list:\n  - model_name: gpt-5-mini\n")

    res = st.resolve(environ={"LLM_MODEL": "litellm_proxy/zzzzzz"})
    errors, _ = st.check(res)

    assert "Did you mean" not in " ".join(errors)
