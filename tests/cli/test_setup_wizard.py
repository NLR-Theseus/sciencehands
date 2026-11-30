"""Tests for `sciencehands init` (sciencehands.setup_wizard).

Answers are scripted per prompt kind — plain `ask` and not-echoed `ask_secret` —
so a test also proves which values were asked for without echo.
"""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from sciencehands import cli, launch, setup_wizard
from sciencehands import settings as st


@pytest.fixture(autouse=True)
def clean_shell(monkeypatch):
    """Resolution reads os.environ; a developer's exported token would change the hints."""
    for s in st.SETTINGS:
        for name in (s.name, *s.aliases):
            monkeypatch.delenv(name, raising=False)


class Script(setup_wizard.Prompter):
    def __init__(self, asks, secrets, *, with_app=False, image="", sfapi=None, hpc=None):
        self.asks, self.secrets = list(asks), list(secrets)
        self.said, self.prompts, self.secret_prompts = [], [], []
        self.with_app = with_app
        self.image = image
        self.sfapi = sfapi
        self.hpc = hpc or {}
        super().__init__(ask=self._ask, ask_secret=self._secret, say=self.said.append)

    def _ask(self, prompt):
        self.prompts.append(prompt)
        if "Agent server image" in prompt:
            return self.image
        # with_app seeds a GitHub App into the settings file; keep its values.
        if self.with_app and any(label in prompt for label in (
            "Private key (.pem) path", "App slug", "Installation id (optional)",
        )):
            return ""
        if "Configure an SFAPI credentials directory" in prompt:
            return "y" if self.sfapi is not None else "n"
        if "SFAPI credentials directory (" in prompt:
            return self.sfapi
        for label in ("Slurm account", "Slurm partition", "Slurm constraint", "Slurm QoS"):
            if label in prompt:
                return self.hpc.get(label, "")
        return self.asks.pop(0)

    def _secret(self, prompt):
        self.secret_prompts.append(prompt)
        return self.secrets.pop(0)

    def done(self):
        assert self.asks == [] and self.secrets == [], "unused scripted answers"

    @property
    def output(self):
        return "\n".join(self.said)


def _pem(tmp_path, mode=0o600, name="key.pem"):
    key = tmp_path / name
    key.write_text("-----BEGIN PRIVATE KEY-----\n")
    key.chmod(mode)
    return key


def _seed_app(target):
    """Put a GitHub App in ``target``, as a configured machine has."""
    if st.read_env_file(target).get("SCIENCEHANDS_GH_APP_CLIENT_ID"):
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    key = _pem(target.parent, name="seeded-app.private-key.pem")
    st.update_env_file(target, {
        "SCIENCEHANDS_GH_APP_CLIENT_ID": "Iv1.seeded",
        "SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH": str(key),
        "SCIENCEHANDS_APP_SLUG": "sciencehands-app",
    })


def _run(script, *, repo="", verify=None, target=None, health=None):
    target = target or st.user_env_file()
    if script.with_app:
        _seed_app(target)
    kwargs = {"verify": verify} if verify else {}
    rc = setup_wizard.run_init(
        target, repo=repo, prompter=script,
        preflight=lambda **kwargs: [], health=health, **kwargs,
    )
    return rc, target


def test_init_prepares_selected_team_before_health(monkeypatch):
    from sciencehands import init_team

    calls = []
    monkeypatch.setattr(
        init_team, "prepare",
        lambda env, p: calls.append(("prepare", env["SCIENCEHANDS_TEAM"])) or True,
    )
    script = Script(
        asks=["", "", "", "", "y"],
        secrets=["", "", ""],
        with_app=True,
    )
    rc, _ = _run(
        script, health=lambda env, repo, say: calls.append(("health", repo)) or 0,
    )
    assert rc == 0
    assert calls == [("prepare", "SH_DEFAULT_TEAM_0"), ("health", None)]


def test_init_output_separates_sections_and_highlights_shell_precedence():
    script = Script(
        asks=["", "", "", "", "y"],
        secrets=["", "", ""],
        with_app=True,
    )

    rc, _ = _run(script)

    script.done()
    assert rc == 0
    assert f"Writing host settings to: {st.user_env_file()}" in script.output
    assert (
        "!!! Values already exported in your shell still win over this file. !!!"
        in script.output
    )
    assert "=== GitHub ===" in script.output
    assert "=== LLM (LiteLLM proxy) ===" in script.output
    assert (
        "=== Optional host-only tokens (never put these in secrets.env) ==="
        in script.output
    )
    assert "=== Checks ===" in script.output
    assert not any("Authenticate as the ScienceHands GitHub App" in p for p in script.prompts)


def test_agent_server_image_is_offered_and_written_only_to_host():
    script = Script(
        asks=["", "", "", "", "y"], secrets=["", "", ""],
        with_app=True, image="registry.example/agent:custom",
    )
    rc, target = _run(script)
    script.done()
    assert rc == 0
    assert any(st.DEFAULT_AGENT_SERVER_IMAGE in p for p in script.prompts)
    assert st.read_env_file(target)["SCIENCEHANDS_AGENT_SERVER_IMAGE"] == "registry.example/agent:custom"
    assert "SCIENCEHANDS_AGENT_SERVER_IMAGE" not in st.read_env_file(st.secrets_env_file())
    assert st.launch_env(st.resolve())["SCIENCEHANDS_AGENT_SERVER_IMAGE"] == "registry.example/agent:custom"


def test_agent_server_default_is_not_pinned():
    script = Script(
        asks=["", "", "", "", "y"], secrets=["", "", ""],
        with_app=True,
    )
    rc, target = _run(script)
    script.done()
    assert rc == 0
    assert "SCIENCEHANDS_AGENT_SERVER_IMAGE" not in st.read_env_file(target)
    assert st.resolve().get("SCIENCEHANDS_AGENT_SERVER_IMAGE") == st.DEFAULT_AGENT_SERVER_IMAGE


def test_agent_server_enter_keeps_a_shell_override(monkeypatch):
    monkeypatch.setenv("SCIENCEHANDS_AGENT_SERVER_IMAGE", "registry.example/agent:shell")
    script = Script(
        asks=["", "", "", "", "y"], secrets=["", "", ""],
        with_app=True,
    )
    rc, target = _run(script)
    script.done()
    assert rc == 0
    assert any("Agent server image [keep using the value from shell]" in p for p in script.prompts)
    assert "SCIENCEHANDS_AGENT_SERVER_IMAGE" not in st.read_env_file(target)
    assert st.launch_env(st.resolve())["SCIENCEHANDS_AGENT_SERVER_IMAGE"] == "registry.example/agent:shell"


def test_skipping_superfacility_does_not_enable_hpc_or_change_existing_settings():
    st.update_env_file(st.secrets_env_file(), {"HPC_BACKEND": "ssh", "NERSC_PARTITION": "shared"})
    script = Script(
        asks=["", "", "", "", "y"], secrets=["", "", ""],
        with_app=True,
    )
    rc, _ = _run(script)
    script.done()
    assert rc == 0
    secrets = st.read_env_file(st.secrets_env_file())
    assert secrets["HPC_BACKEND"] == "ssh"
    assert secrets["NERSC_PARTITION"] == "shared"
    assert "SFAPI_KEY_PATH" not in secrets
    assert "SFAPI_SYSTEM" not in secrets


@pytest.mark.parametrize("answer", ["", "~/custom-sfapi"])
def test_superfacility_path_opt_in_is_written_for_agents(answer):
    script = Script(
        asks=["", "", "", "", "y"], secrets=["", "", ""],
        with_app=True, sfapi=answer,
    )
    rc, _ = _run(script)
    script.done()
    assert rc == 0
    expected = str(Path.home() / (".superfacility" if not answer else "custom-sfapi"))
    secrets = st.read_env_file(st.secrets_env_file())
    assert secrets["SFAPI_KEY_PATH"] == expected
    assert secrets["HPC_BACKEND"] == "sfapi"
    assert secrets["SFAPI_SYSTEM"] == "perlmutter"
    assert secrets["NERSC_PARTITION"] == "debug"
    assert secrets["NERSC_CONSTRAINT"] == "gpu"
    assert any("Slurm partition (optional) [debug]" in p for p in script.prompts)
    assert any("Slurm constraint (optional) [gpu]" in p for p in script.prompts)
    assert any("clientid.txt and priv_key.pem" in p for p in script.prompts)
    assert not any("SFAPI client ID" in p for p in script.prompts)
    assert all(name not in secrets for name in ("NERSC_ACCOUNT", "NERSC_QOS"))


def test_existing_slurm_settings_are_preserved_on_enter():
    st.update_env_file(st.secrets_env_file(), {
        "NERSC_PARTITION": "regular", "NERSC_CONSTRAINT": "cpu",
    })
    script = Script(
        asks=["", "", "", "", "y"], secrets=["", "", ""],
        with_app=True, sfapi="",
    )
    rc, _ = _run(script)
    script.done()
    assert rc == 0
    secrets = st.read_env_file(st.secrets_env_file())
    assert secrets["NERSC_PARTITION"] == "regular"
    assert secrets["NERSC_CONSTRAINT"] == "cpu"


def test_suggested_slurm_settings_can_be_cleared():
    script = Script(
        asks=["", "", "", "", "y"], secrets=["", "", ""],
        with_app=True, sfapi="", hpc={"Slurm partition": "-", "Slurm constraint": "-"},
    )
    rc, _ = _run(script)
    script.done()
    assert rc == 0
    secrets = st.read_env_file(st.secrets_env_file())
    assert "NERSC_PARTITION" not in secrets
    assert "NERSC_CONSTRAINT" not in secrets


def test_superfacility_user_supplied_hpc_settings_reach_agents():
    script = Script(
        asks=["", "", "", "", "y"], secrets=["", "", ""],
        with_app=True, sfapi="/credentials",
        hpc={"Slurm account": "m1234",
             "Slurm partition": "regular", "Slurm constraint": "cpu", "Slurm QoS": "debug"},
    )
    rc, _ = _run(script)
    script.done()
    assert rc == 0
    secrets = st.read_env_file(st.secrets_env_file())
    assert {name: secrets[name] for name in (
        "NERSC_ACCOUNT", "NERSC_PARTITION", "NERSC_CONSTRAINT", "NERSC_QOS"
    )} == {
        "NERSC_ACCOUNT": "m1234", "NERSC_PARTITION": "regular",
        "NERSC_CONSTRAINT": "cpu", "NERSC_QOS": "debug",
    }


def test_existing_sfapi_client_id_is_preserved_without_prompting():
    st.update_env_file(st.secrets_env_file(), {"SFAPI_CLIENT_ID": "client-id"})
    script = Script(
        asks=["", "", "", "", "y"], secrets=["", "", ""],
        with_app=True, sfapi="",
    )
    rc, _ = _run(script)
    script.done()
    assert rc == 0
    assert st.read_env_file(st.secrets_env_file())["SFAPI_CLIENT_ID"] == "client-id"
    assert not any("SFAPI client ID" in p for p in script.prompts)


def test_wizard_sfapi_path_is_mounted_at_the_written_location(tmp_path):
    from sciencehands.app.base_runner import _agent_credential_volumes

    key_dir = tmp_path / "sfapi"
    key_dir.mkdir()
    script = Script(
        asks=["", "", "", "", "y"], secrets=["", "", ""],
        with_app=True, sfapi=str(key_dir),
    )
    rc, _ = _run(script)
    script.done()
    assert rc == 0
    mounts = tmp_path / "mounts"
    mounts.mkdir()
    assert f"{key_dir}:{key_dir}:ro" in _agent_credential_volumes(mounts)


def test_superfacility_can_be_cleared_from_both_files():
    st.update_env_file(st.user_env_file(), {"SFAPI_KEY_PATH": "/old/key"})
    st.update_env_file(st.secrets_env_file(), {"SFAPI_KEY_PATH": "/old/key"})
    script = Script(asks=["", "", "", "", "y"], secrets=["", "", ""], sfapi="-", with_app=True)
    rc, target = _run(script)
    script.done()
    assert rc == 0
    assert "SFAPI_KEY_PATH" not in st.read_env_file(target)
    assert "SFAPI_KEY_PATH" not in st.read_env_file(st.secrets_env_file())


def test_app_setup_writes_only_what_differs_from_a_default(tmp_path):
    key = _pem(tmp_path)
    script = Script(
        asks=["", "Iv23abc", str(key), "", "", "", "", ""],  # host, id, key, slug, inst, model, url, write
        secrets=["", "", ""],                                  # api key, advisor, provision
    )

    rc, target = _run(script)

    script.done()
    assert rc == 0
    assert st.read_env_file(target) == {
        "SCIENCEHANDS_GH_APP_CLIENT_ID": "Iv23abc",
        "SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH": str(key.resolve()),
        "SCIENCEHANDS_APP_SLUG": "sciencehands-app",
    }
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert len(script.secret_prompts) == 3 and "API key" in script.secret_prompts[0]
    assert "settings ok" in script.output


def test_a_key_path_is_asked_again_until_it_exists_and_a_loose_key_is_locked_down(tmp_path):
    loose = _pem(tmp_path, mode=0o644)
    script = Script(
        asks=["", "Iv23abc", str(tmp_path / "missing.pem"), str(loose), "y", "", "", "", "", "y"],
        secrets=["", "", ""],
    )

    rc, target = _run(script)

    script.done()
    assert rc == 0
    assert "No such file" in script.output
    assert stat.S_IMODE(loose.stat().st_mode) == 0o600
    assert st.read_env_file(target)["SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH"] == str(loose.resolve())


def test_enter_keeps_a_value_and_the_clear_marker_removes_one():
    target = st.user_env_file()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("LLM_MODEL='custom-model'\n")
    target.chmod(0o600)
    # Enter keeps the seeded App's Client ID; "-" clears the model.
    script = Script(asks=["", "", "-", "", "y"], secrets=["", "", ""], with_app=True)

    rc, _ = _run(script, target=target)

    script.done()
    assert rc == 0
    saved = st.read_env_file(target)
    assert "LLM_MODEL" not in saved
    assert saved["SCIENCEHANDS_GH_APP_CLIENT_ID"] == "Iv1.seeded"


def test_typing_out_a_default_does_not_pin_it_in_the_file():
    default_url = st.BY_NAME["LLM_BASE_URL"].default
    script = Script(asks=["", "", "", default_url, "y"], secrets=["", "", ""], with_app=True)

    rc, target = _run(script)

    script.done()
    assert rc == 0
    assert "LLM_BASE_URL" not in st.read_env_file(target)


def test_declining_to_write_changes_nothing():
    target = st.user_env_file()
    _seed_app(target)
    before = target.read_text()
    script = Script(asks=["", "", "", "", "n"], secrets=["", "", ""], with_app=True)

    rc, _ = _run(script, target=target)

    script.done()
    assert rc == 1
    assert target.read_text() == before
    assert not st.secrets_env_file().exists()
    # Said plainly: without it, declining just prints a checks report that happens to
    # fail, and never states that nothing was saved.
    assert "Not written." in script.output


# ---- the second file: what agents read -------------------------------------------
# secrets.env is bind-mounted into every agent container and a run cannot start
# without it, so init writes it from the same answers rather than leaving it to hand.


def test_one_set_of_answers_fills_both_files(tmp_path):
    key = _pem(tmp_path)
    script = Script(
        asks=["", "Iv23abc", str(key), "", "",
              "litellm_proxy/claude-sonnet-4-6", "http://proxy:4000/", "y"],
        secrets=["sk-agent-key", "", ""],
    )

    rc, target = _run(script)

    script.done()
    assert rc == 0
    assert "SCIENCEHANDS_GH_APP_CLIENT_ID" in st.read_env_file(target)
    assert st.read_env_file(st.secrets_env_file()) == {
        "LLM_MODEL": "litellm_proxy/claude-sonnet-4-6",
        "SCIENCEHANDS_RUNTIME_STATUS": "true",
        "LLM_API_KEY": "sk-agent-key",
        "LLM_BASE_URL": "http://proxy:4000/",
    }
    assert stat.S_IMODE(st.secrets_env_file().stat().st_mode) == 0o600


def test_values_taken_by_pressing_enter_still_reach_the_agents():
    """The host side can fall back to a default or the proxy config; the container
    cannot see either, so whatever start resolved has to be written out."""
    script = Script(asks=["", "", "", "", "y"], secrets=["", "", ""], with_app=True)

    rc, _ = _run(script)

    script.done()
    assert rc == 0
    assert st.read_env_file(st.secrets_env_file()) == {
        # No GH_TOKEN: agents get the App's token from the daemon, never from here.
        "LLM_MODEL": "litellm_proxy/gpt-5-mini",     # first model the proxy config serves
        "SCIENCEHANDS_RUNTIME_STATUS": "true",
        "LLM_API_KEY": st.BY_NAME["LLM_API_KEY"].default,
        "LLM_BASE_URL": st.BY_NAME["LLM_BASE_URL"].default,
    }


def test_file_configured_home_routes_settings_start_and_init(monkeypatch, tmp_path):
    target = st.user_env_file()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(f"SCIENCEHANDS_HOME={tmp_path / 'deployment'}\n")
    _seed_app(target)
    deployment = tmp_path / "deployment"
    (deployment / "litellm").mkdir(parents=True)
    (deployment / "litellm" / "config.yaml").write_text(
        "model_list:\n  - model_name: deployment-model\n"
    )
    secrets_file = deployment / "secrets.env"
    secrets_file.write_text("GH_TOKEN=ghp_existing_agent_token\n")
    secrets_file.chmod(0o600)

    resolved = st.resolve(environ={})
    assert resolved.values["GH_TOKEN"] == st.Resolved(
        "ghp_existing_agent_token", "secrets.env"
    )
    assert resolved.litellm_config == deployment / "litellm" / "config.yaml"
    assert resolved.litellm_models == ["deployment-model"]

    checked = {}

    def preflight(*, secrets_file=None):
        checked["secrets_file"] = secrets_file
        return []

    monkeypatch.setattr(launch, "preflight", preflight)
    monkeypatch.setattr(launch, "run", lambda *args, **kwargs: 0)
    monkeypatch.setattr("sys.argv", ["sciencehands", "start"])

    assert cli.main() == 0
    assert checked["secrets_file"] == secrets_file

    script = Script(asks=["", "", "", "", "y"], secrets=["", "", ""], with_app=True)

    rc, _ = _run(script, target=target)

    script.done()
    assert rc == 0
    # The old token is removed from the agent file: agents use the App's token.
    assert st.read_env_file(deployment / "secrets.env") == {
        "LLM_MODEL": "litellm_proxy/deployment-model",
        "SCIENCEHANDS_RUNTIME_STATUS": "true",
        "LLM_API_KEY": st.BY_NAME["LLM_API_KEY"].default,
        "LLM_BASE_URL": st.BY_NAME["LLM_BASE_URL"].default,
    }


def test_app_auth_clears_a_stale_token_out_of_the_agent_file(monkeypatch, tmp_path):
    """A static token in secrets.env outranks the rotating one inside the container
    (load_github_token prefers the file), so an old PAT would silently become the
    identity agents act as."""
    secrets = st.secrets_env_file()
    secrets.write_text(
        "export GH_TOKEN=ghp_old\nexport GITHUB_TOKEN=ghp_old\nexport AWS_REGION=us-west-2\n"
    )
    key = _pem(tmp_path)
    monkeypatch.setenv("SCIENCEHANDS_GH_APP_CLIENT_ID", "Iv23abc")
    monkeypatch.setenv("SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH", str(key))
    script = Script(
        asks=["", "", "", "", "", "", "", "y"], secrets=["", "", ""]
    )

    rc, _ = _run(script)

    script.done()
    assert rc == 0
    agents = st.read_env_file(secrets)
    assert "GH_TOKEN" not in agents and "GITHUB_TOKEN" not in agents
    assert agents["AWS_REGION"] == "us-west-2"  # everything else in the file survives
    assert "- GH_TOKEN" in script.output and "mounted into every agent container" in script.output


def test_github_access_is_tested_with_the_resolved_settings():
    seen = {}

    def verify(env, repo):
        seen["env"], seen["repo"] = env, repo
        return "GH_TOKEN can access o/r"

    script = Script(asks=["", "", "", "", "y"], secrets=["", "", ""], with_app=True)
    rc, _ = _run(script, repo="o/r", verify=verify)

    assert rc == 0
    assert seen["repo"] == "o/r"
    assert seen["env"]["SCIENCEHANDS_GH_APP_CLIENT_ID"] == "Iv1.seeded"
    assert "ok: GH_TOKEN can access o/r" in script.output


def test_a_failed_access_check_is_reported_and_fails_init():
    def verify(env, repo):
        raise RuntimeError("GitHub GET /repos/o/r failed: 404")

    script = Script(asks=["", "", "", "", "y"], secrets=["", "", ""], with_app=True)
    rc, target = _run(script, repo="o/r", verify=verify)

    assert rc == 1
    assert "GitHub access check failed: GitHub GET /repos/o/r failed: 404" in script.output
    assert target.exists()  # the settings were still written


def test_setting_errors_skip_the_access_check():
    called = []
    # No GitHub App: a settings error, so the access check is not attempted. The LLM
    # answers are still worth writing.
    script = Script(asks=["", "", "", "", "y"], secrets=["", "", ""])

    rc, _ = _run(script, repo="o/r", verify=lambda env, repo: called.append(repo))

    script.done()
    assert rc == 1
    assert called == []
    assert "no GitHub App configured" in script.output


def test_a_file_outside_the_search_path_is_checked_as_an_env_file(tmp_path):
    target = tmp_path / "elsewhere.env"
    script = Script(asks=["", "", "", "", "y"], secrets=["", "", ""], with_app=True)

    rc, _ = _run(script, target=target)

    assert rc == 0
    assert f"sciencehands start --env-file {target}" in script.output


# ---- GitHub host -----------------------------------------------------------------


def test_an_enterprise_host_is_stored_bare_and_asks_for_a_runner_label(tmp_path):
    script = Script(
        asks=["https://GitHub.NLR.gov/", "theseus-runners", "", "", "", "y"],
        secrets=["", "", ""],
        with_app=True,
    )

    rc, target = _run(script)

    script.done()
    assert rc == 0
    written = st.read_env_file(target)
    assert written["SCIENCEHANDS_GITHUB_HOST"] == "github.nlr.gov"
    assert written["SCIENCEHANDS_TEAM_RUNS_ON"] == "theseus-runners"
    assert "must be registered on github.nlr.gov" in script.output


def test_typing_out_github_com_pins_neither_the_host_nor_a_runner_label():
    # No runner-label prompt follows: the scripted answers would run out of step.
    script = Script(asks=["https://github.com/", "", "", "", "y"], secrets=["", "", ""], with_app=True)

    rc, target = _run(script)

    script.done()
    assert rc == 0
    written = st.read_env_file(target)
    assert "SCIENCEHANDS_GITHUB_HOST" not in written
    assert "SCIENCEHANDS_TEAM_RUNS_ON" not in written


def test_a_host_already_in_the_file_is_kept_and_its_runner_label_offered():
    target = st.user_env_file()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("SCIENCEHANDS_GITHUB_HOST='github.nlr.gov'\nSCIENCEHANDS_TEAM_RUNS_ON='theseus-runners'\n")
    target.chmod(0o600)
    script = Script(asks=["", "", "", "", "", "y"], secrets=["", "", ""], with_app=True)

    rc, _ = _run(script, target=target)

    script.done()
    assert rc == 0
    written = st.read_env_file(target)
    assert written["SCIENCEHANDS_GITHUB_HOST"] == "github.nlr.gov"
    assert written["SCIENCEHANDS_TEAM_RUNS_ON"] == "theseus-runners"


def test_the_access_check_talks_to_the_configured_host(monkeypatch):
    from sciencehands import github_host as ghhost
    import os

    seen = {}

    def verify(env, repo):
        seen["api"] = ghhost.api_base()
        return "GH_TOKEN can access o/r"

    script = Script(asks=["github.nlr.gov", "", "", "", "", "y"], secrets=["", "", ""], with_app=True)
    rc, _ = _run(script, repo="o/r", verify=verify)

    assert rc == 0
    assert seen["api"] == "https://github.nlr.gov/api/v3"
    assert "SCIENCEHANDS_GITHUB_HOST" not in os.environ  # restored after the check


def test_without_an_app_init_says_how_to_get_one_and_offers_no_token():
    """Agents always act as a GitHub App: no App means no start, never a personal token."""
    script = Script(asks=["", "", "", "", "y"], secrets=["", "", ""])

    rc, target = _run(script)

    script.done()
    assert rc == 1
    out = script.output
    assert "sciencehands github-app join" in out and "sciencehands github-app create" in out
    assert "will not start until one is set up" in out
    assert "no GitHub App configured" in out
    assert not any("Personal access token" in p for p in script.prompts + script.secret_prompts)
    assert "GH_TOKEN" not in st.read_env_file(target)


def test_with_app_settings_init_uses_the_app_without_asking(tmp_path):
    key = _pem(tmp_path)
    target = st.user_env_file()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        f"SCIENCEHANDS_GH_APP_CLIENT_ID='Iv23abc'\nSCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH='{key}'\n"
    )
    target.chmod(0o600)
    script = Script(asks=["", "", "", "", "", "", "", "y"], secrets=["", "", ""])  # host id key slug inst model url write

    rc, _ = _run(script, target=target)

    script.done()
    assert rc == 0
    assert "get App settings first" not in script.output  # no guidance needed
    assert "Personal access token" not in " ".join(script.secret_prompts)
    assert st.read_env_file(target)["SCIENCEHANDS_GH_APP_CLIENT_ID"] == "Iv23abc"


def test_clearing_the_client_id_leaves_no_app_and_offers_no_token(tmp_path):
    """"-" at the Client ID used to switch to a personal token; now it just leaves no App."""
    key = _pem(tmp_path)
    target = st.user_env_file()
    st.update_env_file(target, {
        "SCIENCEHANDS_GH_APP_CLIENT_ID": "Iv23abc",
        "SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH": str(key),
        "SCIENCEHANDS_APP_SLUG": "sciencehands-app",
    })
    script = Script(asks=["", "-", "", "", "y"], secrets=["", "", ""])

    rc, _ = _run(script, target=target)

    script.done()
    assert rc == 1
    assert "SCIENCEHANDS_GH_APP_CLIENT_ID" not in st.read_env_file(target)
    assert "GH_TOKEN" not in st.read_env_file(target)
    assert not any("Personal access token" in p for p in script.secret_prompts)
