"""CLI wiring for `sciencehands start`, `init`, and `config show`, and settings
files reaching the commands that talk to a running daemon."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from sciencehands import cli, launch, settings as st, setup_wizard
from sciencehands.common import SUPPRESS_EVENTS_ENV


@pytest.fixture(autouse=True)
def clean_shell(monkeypatch):
    for s in st.SETTINGS:
        for name in (s.name, *s.aliases):
            if name not in ("SCIENCEHANDS_CONTROL_DIR", "SCIENCEHANDS_SESSION_REGISTRY"):
                monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv(SUPPRESS_EVENTS_ENV, raising=False)
    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: False))


@pytest.fixture
def launched(monkeypatch):
    calls = {"preflight": 0}

    def preflight(*, secrets_file=None):
        calls["preflight"] += 1
        return []

    def run(env, daemon_args, **kwargs):
        calls["env"], calls["args"], calls["kwargs"] = env, daemon_args, kwargs
        return 0

    monkeypatch.setattr(launch, "preflight", preflight)
    monkeypatch.setattr(launch, "run", run)
    return calls


def _main(monkeypatch, *argv):
    monkeypatch.setattr("sys.argv", ["sciencehands", *argv])
    return cli.main()


def test_targeted_swe_resume_authorizes_only_the_selected_session(monkeypatch):
    from sciencehands.app import control

    monkeypatch.setattr(cli, "_sessions_for", lambda _: [
        {"session_id": "swe1", "role": "swe-agent", "status": "stopped"},
        {"session_id": "swe2", "role": "swe-agent", "status": "stopped"},
    ])
    monkeypatch.setattr(cli, "_warn_if_no_daemon", lambda *_: None)
    control.record_stopped("o/r", ["swe1", "swe2"])

    assert _main(monkeypatch, "resume", "--repo", "o/r", "--session-id", "swe1") == 0

    assert control.read_control("o/r").manual_resumes == ["swe1"]


@pytest.mark.parametrize("role,status,mode", [
    ("cosolver", "stopped", "running"),
    ("swe-agent", "running", "running"),
    ("swe-agent", "stopped", "stopped"),
])
def test_targeted_resume_rejects_non_swe_live_or_held_sessions(monkeypatch, role, status, mode):
    from sciencehands.app import control

    monkeypatch.setattr(cli, "_sessions_for", lambda _: [
        {"session_id": "one", "role": role, "status": status},
    ])
    control.set_mode("o/r", control.RunMode(mode))

    assert _main(monkeypatch, "resume", "--repo", "o/r", "--session-id", "one") == 1
    assert control.read_control("o/r").manual_resumes == []
    assert control.read_control("o/r").mode.value == mode


@pytest.mark.parametrize("target_issue", [None, 436])
def test_resume_reports_crashed_sessions_without_restart_eligibility(
    monkeypatch, capsys, target_issue,
):
    from sciencehands.app import control

    sid = "sh_cosolver_o__r__issue436"
    monkeypatch.setattr(cli, "_sessions_for", lambda _: [
        {"session_id": sid, "role": "cosolver", "status": "crashed", "issue_number": 436},
    ])
    monkeypatch.setattr(cli, "_warn_if_no_daemon", lambda *_: None)
    args = ["resume", "--repo", "o/r"]
    if target_issue is not None:
        args += ["--issue", str(target_issue)]

    assert _main(monkeypatch, *args) == 0

    err = capsys.readouterr().err
    assert f"{sid} is crashed and has no resume eligibility" in err
    assert "this resume request will not restart it" in err
    stop = err.index("sciencehands stop --repo o/r --issue 436")
    wait = err.index(f"Wait for the poller to log: control: stopped {sid}")
    resume = err.index("sciencehands resume --repo o/r --issue 436")
    assert stop < wait < resume
    assert control.read_control("o/r").stopped_sessions == []


@pytest.mark.parametrize("status,eligible,target_issue", [
    ("crashed", True, 436),
    ("running", False, 436),
    ("crashed", False, 437),
])
def test_resume_does_not_warn_for_eligible_live_or_unselected_sessions(
    monkeypatch, capsys, status, eligible, target_issue,
):
    from sciencehands.app import control

    sid = "sh_cosolver_o__r__issue436"
    monkeypatch.setattr(cli, "_sessions_for", lambda _: [
        {"session_id": sid, "role": "cosolver", "status": status, "issue_number": 436},
    ])
    monkeypatch.setattr(cli, "_warn_if_no_daemon", lambda *_: None)
    if eligible:
        control.record_stopped("o/r", [sid])

    assert _main(monkeypatch, "resume", "--repo", "o/r", "--issue", str(target_issue)) == 0
    assert "has no resume eligibility" not in capsys.readouterr().err


def _app_settings():
    """A configured GitHub App (key file included), as `start` requires."""
    key = st.user_env_file().parent / "test-app.private-key.pem"
    key.parent.mkdir(parents=True, exist_ok=True)
    key.write_text("-----BEGIN PRIVATE KEY-----\n")
    key.chmod(0o600)
    return {
        "SCIENCEHANDS_GH_APP_CLIENT_ID": "Iv1.test",
        "SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH": str(key),
        "SCIENCEHANDS_APP_SLUG": "sciencehands-app",
    }


def _app_lines():
    return "".join(f"{k}='{v}'\n" for k, v in _app_settings().items())


def _with_app(monkeypatch):
    for k, v in _app_settings().items():
        monkeypatch.setenv(k, v)


def _user_file(text):
    path = st.user_env_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o600)
    return path


# ---- start -------------------------------------------------------------------


def test_start_refuses_without_credentials_and_launches_nothing(monkeypatch, launched, capsys):
    assert _main(monkeypatch, "start", "--repo", "o/r") == 2
    assert launched["preflight"] == 0 and "run" not in launched
    assert "no GitHub App configured" in capsys.readouterr().err


def test_start_keeps_its_own_flags_and_passes_the_rest_to_the_daemon(monkeypatch, launched):
    _with_app(monkeypatch)

    rc = _main(
        monkeypatch, "start", "--repo", "o/r", "--with-simulated-research-advisor",
        "--clear-sessions", "--advisor-role-config", "level3.yaml", "--", "--dry-run",
    )

    assert rc == 0
    assert launched["args"] == ["--repo", "o/r", "--clear-sessions", "--dry-run"]
    assert launched["kwargs"] == {"with_advisor": True, "advisor_role_config": "level3.yaml"}


def test_start_hands_the_daemon_settings_files_and_defaults_but_not_event_suppression(
    monkeypatch, launched
):
    _user_file(_app_lines() + "SCIENCEHANDS_TAG=alex\n")

    assert _main(monkeypatch, "start") == 0

    env = launched["env"]
    assert env["SCIENCEHANDS_GH_APP_CLIENT_ID"] == "Iv1.test"
    assert env["LLM_MODEL"] == "litellm_proxy/gpt-5-mini"  # first model the proxy serves
    assert env["SCIENCEHANDS_TAG"] == "alex"
    # The overlay variation #130 reads at session start. run_app.sh used to export it;
    # now only `start` can, and a shell value has to be able to override the default.
    assert env["SCIENCEHANDS_TEAM"] == "SH_DEFAULT_TEAM_0"
    assert SUPPRESS_EVENTS_ENV not in env


def test_start_names_the_model_it_resolved_and_where_it_came_from(monkeypatch, launched, capsys):
    """The model is the one setting whose fallback is data, so it is worth seeing."""
    _with_app(monkeypatch)

    assert _main(monkeypatch, "start") == 0

    line = next(ln for ln in capsys.readouterr().out.splitlines() if "model:" in ln)
    assert "litellm_proxy/gpt-5-mini" in line
    assert "first model in" in line


def test_enable_otel_needs_an_endpoint_and_fills_in_the_rest(monkeypatch, launched, capsys):
    _with_app(monkeypatch)
    assert _main(monkeypatch, "start", "--enable-otel") == 2
    assert "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT" in capsys.readouterr().err

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "http://10.0.0.5:4318")
    assert _main(monkeypatch, "start", "--enable-otel") == 0
    assert launched["env"]["OTEL_EXPORTER_OTLP_TRACES_PROTOCOL"] == "http/protobuf"
    assert launched["env"]["OTEL_SERVICE_NAME"] == "openhands"


def test_host_problems_block_the_launch(monkeypatch, launched, capsys):
    _with_app(monkeypatch)
    monkeypatch.setattr(
        launch, "preflight", lambda *, secrets_file=None: ["Docker is not running."]
    )

    assert _main(monkeypatch, "start") == 2
    assert "run" not in launched
    assert "Docker is not running." in capsys.readouterr().err


def test_on_a_terminal_start_offers_init_then_checks_again(monkeypatch, launched):
    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(cli, "_confirm", lambda prompt: True)

    def fake_init(target, **kwargs):
        st.update_env_file(target, _app_settings())
        return 0

    monkeypatch.setattr(setup_wizard, "run_init", fake_init)

    assert _main(monkeypatch, "start") == 0
    assert launched["env"]["SCIENCEHANDS_GH_APP_CLIENT_ID"] == "Iv1.test"


# ---- the other commands read the same files ----------------------------------------


def test_status_finds_the_registry_named_in_the_settings_file(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("SCIENCEHANDS_SESSION_REGISTRY")  # set by conftest; the file must supply it
    registry = tmp_path / "elsewhere_sessions.json"
    registry.write_text(json.dumps({"sessions": {"sh_coadvisor_o__r_0": {
        "session_id": "sh_coadvisor_o__r_0", "repo": "o/r", "status": "running", "role": "coadvisor",
    }}}))
    _user_file(
        f"SCIENCEHANDS_SESSION_REGISTRY={registry}\n"
        "SCIENCEHANDS_CONDENSER_MAX_SIZE_OVERRIDE=invalid\n"
    )

    assert _main(monkeypatch, "status", "--repo", "o/r") == 0
    assert "sh_coadvisor_o__r_0" in capsys.readouterr().out


@pytest.mark.parametrize("command", ["pause", "stop"])
def test_pause_and_stop_work_with_invalid_launch_numeric_setting(
    monkeypatch, command
):
    _user_file("SCIENCEHANDS_CONDENSER_MAX_SIZE_OVERRIDE=invalid\n")
    calls = []

    def fake_set_mode(*args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(requested_at="now")

    monkeypatch.setattr(cli, "set_mode", fake_set_mode)
    monkeypatch.setattr(cli, "_warn_if_no_daemon", lambda *args: None)

    assert _main(monkeypatch, command, "--repo", "o/r") == 0
    assert calls[0][0][0] == "o/r"


def test_an_unknown_flag_on_a_control_command_is_still_an_error(monkeypatch):
    with pytest.raises(SystemExit) as exc:
        _main(monkeypatch, "status", "--repo", "o/r", "--bogus")
    assert exc.value.code == 2


# ---- config show / init ---------------------------------------------------------


def test_config_show_masks_secrets_and_names_each_source(monkeypatch, capsys):
    _user_file("GH_TOKEN='ghp_verysecretvalue_9876'\n")

    assert _main(monkeypatch, "config", "show") == 0

    out = capsys.readouterr().out
    assert "ghp_verysecretvalue_9876" not in out
    assert "ghp_…9876" in out
    assert "[default]" in out and st.display_path(st.user_env_file()) in out


@pytest.mark.parametrize("before", [True, False])
def test_env_file_works_before_or_after_the_subcommand(monkeypatch, capsys, tmp_path, before):
    extra = tmp_path / "extra.env"
    extra.write_text("LLM_MODEL=from-extra\n")
    argv = (["--env-file", str(extra), "config", "show"] if before
            else ["config", "show", "--env-file", str(extra)])

    assert _main(monkeypatch, *argv) == 0
    assert "from-extra" in capsys.readouterr().out


@pytest.mark.parametrize("output_option", [None, "--output-file"])
@pytest.mark.parametrize("before", [True, False])
def test_init_distinguishes_input_from_output(monkeypatch, tmp_path, output_option, before):
    source = tmp_path / "source.env"
    destination = tmp_path / "destination.env"
    seen = {}

    def fake_init(target, **kwargs):
        seen["target"] = target
        seen.update(kwargs)
        return 0

    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(setup_wizard, "run_init", fake_init)
    argv = (["--env-file", str(source), "init"] if before
            else ["init", "--env-file", str(source)])
    if output_option:
        argv += [output_option, str(destination)]

    assert _main(monkeypatch, *argv) == 0
    assert seen["env_file"] == source
    assert seen["target"] == (destination if output_option else st.user_env_file())


def test_init_rejects_the_removed_file_alias(monkeypatch, tmp_path, capsys):
    with pytest.raises(SystemExit) as exc:
        _main(monkeypatch, "init", "--file", str(tmp_path / "settings.env"))

    assert exc.value.code == 2
    assert "unrecognized arguments: --file" in capsys.readouterr().err


# ---- help ----------------------------------------------------------------------


def test_init_help_distinguishes_reading_from_writing(monkeypatch, capsys):
    assert _main(monkeypatch, "help", "init") == 0

    out = " ".join(capsys.readouterr().out.split())
    assert "--output-file" in out and "--file" not in out
    assert "Read settings from PATH, overriding the user settings file" in out
    assert "Write host settings to PATH" in out
    assert "does not redirect agent secrets" in out


def test_help_prints_exactly_what_dash_h_prints(monkeypatch, capsys):
    assert _main(monkeypatch, "help") == 0
    spelled_out = capsys.readouterr().out

    with pytest.raises(SystemExit) as exc:
        _main(monkeypatch, "-h")

    assert exc.value.code == 0
    assert capsys.readouterr().out == spelled_out
    assert "reset-repo" in spelled_out and "start" in spelled_out


def test_help_takes_a_command(monkeypatch, capsys):
    assert _main(monkeypatch, "help", "start") == 0

    out = capsys.readouterr().out
    assert "usage: sciencehands start" in out
    assert "--with-simulated-research-advisor" in out


def test_help_for_an_unknown_command_lists_the_real_ones(monkeypatch, capsys):
    with pytest.raises(SystemExit) as exc:
        _main(monkeypatch, "help", "strat")

    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "unknown command 'strat'" in err and "reset-repo" in err


def test_help_needs_no_repo_even_when_several_are_controlled(monkeypatch, capsys):
    """`status` exits here asking which repo; explaining the commands must not."""
    from sciencehands.app import control

    control.set_mode("o/one", control.RunMode.PAUSED)
    control.set_mode("o/two", control.RunMode.PAUSED)

    assert _main(monkeypatch, "help") == 0
    assert "usage: sciencehands" in capsys.readouterr().out


def test_init_will_not_prompt_without_a_terminal(monkeypatch, capsys):
    assert _main(monkeypatch, "init") == 2
    assert "not a terminal" in capsys.readouterr().err
    assert not st.user_env_file().exists()


# ---- a leftover hold must not silently swallow a `start` -------------------
#
# The control file outlives the daemon, so a repo stopped yesterday comes back
# held today: the daemon polls, queues triggers and starts nothing, which reads
# as a broken start rather than a remembered decision.


def _held(repo, mode):
    from sciencehands.app.control import set_mode

    set_mode(repo, mode, note="maintenance")


def test_start_clears_a_leftover_stop(monkeypatch, capsys, launched):
    from sciencehands.app.control import RunMode, read_control

    _user_file(_app_lines() + "LLM_MODEL=litellm_proxy/gpt-5-mini\n")
    _held("owner/demo", RunMode.STOPPED)

    _main(monkeypatch, "start", "--repo", "owner/demo")

    assert read_control("owner/demo").mode is RunMode.RUNNING
    out = capsys.readouterr().out
    assert "cleared the stopped hold" in out
    assert "--keep-hold" in out, "the opt-out has to be discoverable"


def test_start_clears_a_leftover_pause(monkeypatch, capsys, launched):
    from sciencehands.app.control import RunMode, read_control

    _user_file(_app_lines() + "LLM_MODEL=litellm_proxy/gpt-5-mini\n")
    _held("owner/demo", RunMode.PAUSED)

    _main(monkeypatch, "start", "--repo", "owner/demo")

    assert read_control("owner/demo").mode is RunMode.RUNNING


def test_keep_hold_preserves_it(monkeypatch, capsys, launched):
    """A supervisor restarting a deliberately stopped daemon wants the hold kept."""
    from sciencehands.app.control import RunMode, read_control

    _user_file(_app_lines() + "LLM_MODEL=litellm_proxy/gpt-5-mini\n")
    _held("owner/demo", RunMode.STOPPED)

    _main(monkeypatch, "start", "--repo", "owner/demo", "--keep-hold")

    assert read_control("owner/demo").mode is RunMode.STOPPED
    assert "starting no sessions" in capsys.readouterr().out


def test_a_running_repo_is_left_alone(monkeypatch, capsys, launched):
    _user_file(_app_lines() + "LLM_MODEL=litellm_proxy/gpt-5-mini\n")

    _main(monkeypatch, "start", "--repo", "owner/demo")

    assert "cleared the" not in capsys.readouterr().out


def test_the_daemon_still_starts_when_the_repo_cannot_be_determined(
    monkeypatch, capsys, launched
):
    """`start` forwards unknown flags, so --repo may simply not be there."""
    _user_file(_app_lines() + "LLM_MODEL=litellm_proxy/gpt-5-mini\n")

    assert _main(monkeypatch, "start") == 0


def test_start_does_not_offer_init_for_a_shell_exported_model(monkeypatch, capsys, launched):
    """init writes a file; a shell export outranks every file.

    Offering it sends the operator through the whole wizard to be told the same
    thing again — which is exactly what happened.
    """
    _user_file(_app_lines() + "LLM_MODEL=litellm_proxy/gpt-5-mini\n")
    monkeypatch.setenv("LLM_MODEL", "litellm_proxy/not-served")
    asked = []
    monkeypatch.setattr(cli, "_confirm", lambda prompt: asked.append(prompt) or False)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)

    assert _main(monkeypatch, "start", "--repo", "owner/demo") == 2
    assert asked == [], "init writes a file; the shell outranks every file"


def test_start_still_offers_init_for_a_file_problem(monkeypatch, capsys, launched):
    """A file problem is exactly what init exists to fix, so keep offering it."""
    _user_file(_app_lines() + "LLM_MODEL=litellm_proxy/not-served\n")
    asked = []
    monkeypatch.setattr(cli, "_confirm", lambda prompt: asked.append(prompt) or False)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)

    _main(monkeypatch, "start", "--repo", "owner/demo")

    assert asked == ["Run `sciencehands init` to fix this now?"]
