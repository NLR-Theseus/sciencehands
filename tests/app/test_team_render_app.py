"""`sciencehands github-app create --renderer` (sciencehands/app/team_render_app.py)."""

import json
import stat
import subprocess
from pathlib import Path

import pytest

from sciencehands import settings as st
from sciencehands.app import github_app_create as gac
from sciencehands.app import team_render_app as tra

PEM = "-----BEGIN RSA PRIVATE KEY-----\nfake\n-----END RSA PRIVATE KEY-----\n"
CONV = {"id": 4242, "slug": "sh-renderer", "client_id": "Iv1.abc", "pem": PEM,
        "html_url": "https://github.example.com/apps/sh-renderer"}


@pytest.fixture(autouse=True)
def _no_host_settings(monkeypatch):
    for name in ("SCIENCEHANDS_GITHUB_HOST", "GH_HOST", "GITHUB_API_BASE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(tra.gh_app_auth, "mint_jwt", lambda cid, pem: "jwt")


class _Resp:
    def __init__(self, status, body):
        self.status_code, self._body, self.text = status, body, json.dumps(body)

    def json(self):
        return self._body


def _app(tmp_path):
    return tra.RendererApp(4242, "sh-renderer", "Iv1.abc", tmp_path / "k.pem",
                           "https://github.com/apps/sh-renderer/installations/new")


def test_manifest_asks_only_for_contents_and_discussions():
    m = gac.load_manifest("R", "http://127.0.0.1:1/callback", tra.MANIFEST_PATH)
    assert m["default_permissions"] == {"contents": "write", "discussions": "write", "metadata": "read"}
    assert m["public"] is False and m["default_events"] == []
    assert "hook_attributes" not in m  # GitHub rejects hook_attributes without a url


def test_save_renderer_writes_the_key_and_the_app_id(tmp_path):
    settings_file = tmp_path / "cfg" / ".env"

    app = tra.save_renderer(CONV, "github.com", settings_file)

    assert app.app_id == 4242 and app.key_path == settings_file.parent / "sh-renderer-4242.private-key.pem"
    assert app.key_path.read_text() == PEM
    assert stat.S_IMODE(app.key_path.stat().st_mode) == 0o600
    assert "SCIENCEHANDS_TEAM_RENDER_APP_ID='4242'" in settings_file.read_text()
    with pytest.raises(gac.AppCreateError, match="not overwriting"):
        tra.save_renderer(CONV, "github.com", settings_file)


def test_a_recreated_app_with_the_same_slug_gets_its_own_key_file(tmp_path):
    settings_file = tmp_path / ".env"
    old = tra.save_renderer(CONV, "github.com", settings_file)
    new = tra.save_renderer(dict(CONV, id=4243), "github.com", settings_file)
    assert old.key_path != new.key_path and new.key_path.read_text() == PEM
    assert "SCIENCEHANDS_TEAM_RENDER_APP_ID='4243'" in settings_file.read_text()


def test_wait_for_installation_polls_until_the_owner_installs_it(tmp_path):
    lists = iter([
        [],
        [{"id": 1, "account": {"login": "someone-else"}, "repository_selection": "all"}],
        [{"id": 7, "account": {"login": "Theseus"}, "repository_selection": "selected"}],
    ])
    pages = {1: [{"full_name": f"theseus/r{i}"} for i in range(100)], 2: [{"full_name": "theseus/last"}]}
    calls = []

    def get(url, headers, timeout, params=None):
        calls.append((url, headers["Authorization"]))
        if url.endswith("/app/installations"):
            return _Resp(200, next(lists))
        return _Resp(200, {"repositories": pages[params["page"]]})

    def post(url, headers, timeout):
        assert url == "https://github.nlr.gov/api/v3/app/installations/7/access_tokens"
        return _Resp(201, {"token": "ghs_inst"})

    inst = tra.wait_for_installation(_app(tmp_path), PEM, "github.nlr.gov", owner="theseus",
                                     get=get, post=post, sleep=lambda s: None)

    assert inst.account == "Theseus" and inst.selection == "selected"
    assert len(inst.repos) == 101 and inst.repos[-1] == "theseus/last"
    assert calls[-1] == ("https://github.nlr.gov/api/v3/installation/repositories", "Bearer ghs_inst")


def test_wait_for_installation_gives_up_with_the_install_link(tmp_path):
    get = lambda url, headers, timeout, params=None: _Resp(200, [])
    with pytest.raises(gac.AppCreateError, match="installations/new"):
        tra.wait_for_installation(_app(tmp_path), PEM, "github.com", get=get,
                                  post=None, sleep=lambda s: None, timeout_s=0)


class _FakeGh:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def __call__(self, argv, input=None, env=None, capture_output=True, text=True):
        self.calls.append((argv, input, env))
        rc = 1 if self.fail else 0
        return subprocess.CompletedProcess(argv, rc, stdout="", stderr="HTTP 403: Must have admin rights" if rc else "")


def test_org_secrets_are_shared_with_the_installed_repos_and_the_key_goes_through_stdin(tmp_path):
    gh, said = _FakeGh(), []

    ok = tra.set_secrets(_app(tmp_path), PEM, "github.nlr.gov", org="theseus",
                         repos=["theseus/a", "theseus/b"], selection="selected", say=said.append, run=gh)

    assert ok
    (id_argv, _, env), (key_argv, key_in, _) = gh.calls
    assert id_argv == ["gh", "secret", "set", "TEAM_RENDER_APP_ID", "--org", "theseus",
                       "--visibility", "selected", "--repos", "a,b", "--body", "4242"]
    assert key_argv[:4] == ["gh", "secret", "set", "TEAM_RENDER_APP_PRIVATE_KEY"] and PEM not in key_argv
    assert key_in == PEM
    assert env["GH_HOST"] == "github.nlr.gov"


def test_org_installed_on_all_repos_shares_the_secrets_with_all(tmp_path):
    gh = _FakeGh()
    tra.set_secrets(_app(tmp_path), PEM, "github.com", org="acme", repos=[], selection="all",
                    say=lambda m: None, run=gh)
    assert gh.calls[0][0][4:8] == ["--org", "acme", "--visibility", "all"]


def test_personal_account_secrets_go_on_each_repo(tmp_path):
    gh = _FakeGh()
    tra.set_secrets(_app(tmp_path), PEM, "github.com", org=None, repos=["me/a", "me/b"],
                    selection="selected", say=lambda m: None, run=gh)
    assert [c[0][4:6] for c in gh.calls] == [["--repo", "me/a"]] * 2 + [["--repo", "me/b"]] * 2


def test_a_failed_secret_prints_the_commands_to_run_by_hand(tmp_path):
    said = []
    ok = tra.set_secrets(_app(tmp_path), PEM, "github.com", org=None, repos=["me/a"],
                         selection="selected", say=said.append, run=_FakeGh(fail=True))
    out = "\n".join(said)
    assert not ok
    assert "Must have admin rights" in out
    assert "gh secret set TEAM_RENDER_APP_ID --repo me/a --body 4242" in out
    assert f"gh secret set TEAM_RENDER_APP_PRIVATE_KEY --repo me/a < {tmp_path / 'k.pem'}" in out


@pytest.fixture()
def flow(tmp_path, monkeypatch):
    """run_create_renderer with GitHub, gh and the browser faked."""
    seen = {"bypass": [], "opened": [], "taken": set()}
    monkeypatch.setattr(gac, "name_taken", lambda name, host, get=None: name in seen["taken"])
    monkeypatch.setattr(gac, "wait_for_code",
                        lambda action, name, *a, **k: (seen.update(manifest=k["manifest_path"], name=name), "code")[1])
    monkeypatch.setattr(gac, "convert_code", lambda code, host: dict(CONV))
    monkeypatch.setattr(gac, "new_app_url", lambda host, org=None: seen.update(org=org) or "https://x/new")
    monkeypatch.setattr(tra, "ensure_team_render_bypass",
                        lambda repo, token, app_id, **k: seen["bypass"].append((repo, token, app_id)))

    def run(install, gh=None, **kw):
        monkeypatch.setattr(tra, "wait_for_installation",
                            lambda *a, **k: seen.update(install_owner=k.get("owner")) or install)
        gh = gh or _FakeGh()

        def fake_run(argv, **k):
            if argv[:3] == ["gh", "auth", "token"]:
                return subprocess.CompletedProcess(argv, 0, stdout="gho_admin\n", stderr="")
            if argv[:2] == ["gh", "api"]:
                kind = "Organization" if argv[2] == "users/acme" else "User"
                return subprocess.CompletedProcess(argv, 0, stdout=kind + "\n", stderr="")
            return gh(argv, **k)

        said = []
        app = tra.run_create_renderer(settings_file=tmp_path / ".env", open_browser=seen["opened"].append,
                                      say=said.append, run=fake_run, **kw)
        return app, gh, "\n".join(said)

    return run, seen


def test_the_whole_flow_configures_the_installed_repos(flow, tmp_path):
    run, seen = flow
    app, gh, out = run(tra.Installation("me", "selected", ["me/a"]))

    assert seen["manifest"] == tra.MANIFEST_PATH
    assert seen["opened"] == [app.install_url]
    assert [c[0][3] for c in gh.calls] == ["TEAM_RENDER_APP_ID", "TEAM_RENDER_APP_PRIVATE_KEY"]
    assert seen["bypass"] == [("me/a", "gho_admin", 4242)]
    assert "SCIENCEHANDS_TEAM_RENDER_APP_ID='4242'" in (tmp_path / ".env").read_text()
    assert "Done." in out


def test_a_taken_default_name_falls_back_to_one_with_the_owner(flow):
    run, seen = flow
    seen["taken"].add(tra.DEFAULT_NAME)
    _, _, out = run(tra.Installation("me", "selected", ["me/a"]), repos=["me/a"])
    assert seen["name"] == "ScienceHands Team Renderer me"
    assert "App names are unique across all of github.com" in out


def test_explicit_repos_win_over_the_installation(flow):
    run, seen = flow
    run(tra.Installation("me", "selected", ["me/a", "me/b"]), repos=["me/b"])
    assert seen["bypass"] == [("me/b", "gho_admin", 4242)]


def test_a_personal_install_on_all_repos_needs_explicit_repos(flow):
    run, seen = flow
    _, gh, out = run(tra.Installation("me", "all", ["me/a", "me/b"]))
    assert gh.calls == [] and seen["bypass"] == []
    assert "No repositories to configure" in out


def test_cli_rejects_repo_without_renderer(capsys, monkeypatch):
    from sciencehands import cli

    monkeypatch.setattr("sys.argv", ["sciencehands", "github-app", "create", "--repo", "o/r"])
    assert cli.main() == 2
    assert "--repo applies only with --renderer" in capsys.readouterr().err


def test_repos_owned_by_an_org_create_the_app_under_that_org(flow):
    run, seen = flow
    _, gh, _ = run(tra.Installation("acme", "selected", ["acme/x"]), repos=["acme/x"])
    assert seen["org"] == "acme" and seen["install_owner"] == "acme"
    assert gh.calls[0][0][4:10] == ["--org", "acme", "--visibility", "selected", "--repos", "x"]


def test_repos_owned_by_a_person_create_a_personal_app_installed_there(flow):
    run, seen = flow
    _, gh, out = run(tra.Installation("me", "selected", ["me/x"]), repos=["me/x"])
    assert seen["org"] is None and seen["install_owner"] == "me"
    assert gh.calls[0][0][4:6] == ["--repo", "me/x"]
    assert "Sign in to github.com as me" in out


def test_an_org_install_on_all_repos_shares_the_secrets_with_all(flow):
    run, seen = flow
    _, gh, _ = run(tra.Installation("acme", "all", ["acme/x", "acme/y"]), org="acme")
    assert gh.calls[0][0][4:8] == ["--org", "acme", "--visibility", "all"]
    assert seen["bypass"] == []  # the daemon adds it per repo at startup


@pytest.mark.parametrize("org, repos, match", [
    (None, ["a/x", "b/y"], "different owners"),
    ("acme", ["other/x"], "does not own"),
    (None, ["no-slash"], "expected OWNER/REPO"),
])
def test_owner_mistakes_are_caught_before_anything_is_created(org, repos, match):
    with pytest.raises(gac.AppCreateError, match=match):
        tra.resolve_owner(org, repos, "github.com", run=_FakeGh())


def test_owner_lookup_failure_says_to_log_in():
    with pytest.raises(gac.AppCreateError, match="gh auth login --hostname github.nlr.gov"):
        tra.resolve_owner(None, ["me/x"], "github.nlr.gov", run=_FakeGh(fail=True))
