"""`sciencehands github-app create`: the GitHub App manifest flow (sciencehands/app/github_app_create.py)."""

import html
import json
import os
import re
import socket
import stat
from pathlib import Path
import urllib.error
import urllib.request

import pytest

from sciencehands import settings as st
from sciencehands.app import github_app_create as gac


@pytest.fixture(autouse=True)
def _no_host_settings(monkeypatch):
    for name in ("SCIENCEHANDS_GITHUB_HOST", "GH_HOST", "GITHUB_API_BASE"):
        monkeypatch.delenv(name, raising=False)


def test_manifest_asks_for_no_webhook_and_least_privilege():
    m = gac.load_manifest("My ScienceHands", "http://127.0.0.1:1/callback")
    assert m["name"] == "My ScienceHands"
    assert m["redirect_url"] == "http://127.0.0.1:1/callback"
    assert "hook_attributes" not in m and m["default_events"] == []  # ScienceHands polls
    assert m["public"] is False
    assert m["default_permissions"]["metadata"] == "read"
    # Never ask for these by default; reset-repo and ruleset writes use an admin token.
    for broad in ("administration", "secrets", "actions", "codespaces", "packages"):
        assert broad not in m["default_permissions"]


@pytest.mark.parametrize(
    "host, org, new, install",
    [
        ("github.com", None, "https://github.com/settings/apps/new",
         "https://github.com/apps/sh/installations/new"),
        ("github.com", "acme", "https://github.com/organizations/acme/settings/apps/new",
         "https://github.com/apps/sh/installations/new"),
        ("github.nlr.gov", "theseus", "https://github.nlr.gov/organizations/theseus/settings/apps/new",
         "https://github.nlr.gov/github-apps/sh/installations/new"),
    ],
)
def test_urls_follow_the_host_and_owner(host, org, new, install):
    assert gac.new_app_url(host, org) == new
    assert gac.install_url(host, "sh") == install


class _Resp:
    def __init__(self, status, body):
        self.status_code, self._body = status, body
        self.text = json.dumps(body)

    def json(self):
        return self._body


def test_convert_code_posts_to_the_hosts_api():
    seen = {}

    def post(url, headers, timeout):
        seen["url"] = url
        return _Resp(201, {"slug": "sh"})

    assert gac.convert_code("abc", "github.nlr.gov", post=post) == {"slug": "sh"}
    assert seen["url"] == "https://github.nlr.gov/api/v3/app-manifests/abc/conversions"


def test_convert_code_explains_an_expired_code():
    with pytest.raises(gac.AppCreateError, match="expire after an hour"):
        gac.convert_code("abc", "github.com", post=lambda *a, **k: _Resp(404, {"message": "Not Found"}))


CONV = {"slug": "acme-sh", "client_id": "Iv1.abc", "pem": "-----BEGIN RSA PRIVATE KEY-----\nx\n",
        "html_url": "https://github.com/apps/acme-sh"}


def test_save_credentials_writes_a_private_key_and_the_settings(tmp_path):
    settings_file = tmp_path / ".env"
    settings_file.write_text("SCIENCEHANDS_GH_APP_INSTALLATION_ID='999'\nLLM_MODEL='m'\n")

    app = gac.save_credentials(CONV, "github.com", settings_file)

    assert app.key_path == tmp_path / "acme-sh.private-key.pem"
    assert app.key_path.read_text() == CONV["pem"]
    assert stat.S_IMODE(app.key_path.stat().st_mode) == 0o600
    saved = st.read_env_file(settings_file)
    assert saved["SCIENCEHANDS_GH_APP_CLIENT_ID"] == "Iv1.abc"
    assert saved["SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH"] == str(app.key_path)
    assert saved["SCIENCEHANDS_APP_SLUG"] == "acme-sh"
    assert "SCIENCEHANDS_GH_APP_INSTALLATION_ID" not in saved  # an old App's id would win
    assert saved["LLM_MODEL"] == "m"
    # Recorded even for github.com: the App exists only there.
    assert saved["SCIENCEHANDS_GITHUB_HOST"] == "github.com"
    assert app.install_url == "https://github.com/apps/acme-sh/installations/new"


def test_save_credentials_records_an_enterprise_host(tmp_path):
    settings_file = tmp_path / ".env"
    gac.save_credentials(CONV, "github.nlr.gov", settings_file)
    assert st.read_env_file(settings_file)["SCIENCEHANDS_GITHUB_HOST"] == "github.nlr.gov"


def test_save_credentials_never_overwrites_a_key(tmp_path):
    (tmp_path / "acme-sh.private-key.pem").write_text("old")
    with pytest.raises(gac.AppCreateError, match="already exists"):
        gac.save_credentials(CONV, "github.com", tmp_path / ".env")
    assert (tmp_path / "acme-sh.private-key.pem").read_text() == "old"


def test_the_key_is_created_exclusively_with_mode_600(tmp_path, monkeypatch):
    """Never 0644 even for a moment: another user could open it before a chmod."""
    calls = []
    real_open = os.open

    def spy(path, flags, mode=0o777):
        calls.append((Path(path).name, flags, mode))
        return real_open(path, flags, mode)

    monkeypatch.setattr(gac.os, "open", spy)
    gac.save_credentials(CONV, "github.com", tmp_path / ".env")

    name, flags, mode = next(c for c in calls if c[0].endswith(".pem"))
    assert flags & os.O_EXCL and flags & os.O_CREAT
    assert mode == 0o600


def test_a_relative_settings_file_saves_an_absolute_key_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    app = gac.save_credentials(CONV, "github.com", Path("cfg/test.env"))

    saved = st.read_env_file(tmp_path / "cfg" / "test.env")["SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH"]
    assert Path(saved).is_absolute()
    assert Path(saved) == tmp_path / "cfg" / "acme-sh.private-key.pem" == app.key_path


def _fake_browser(callback_query):
    """Load the start page, check its form, then come back the way GitHub would."""
    seen = {}

    def open_browser(url):
        # A browser often opens a spare connection and never uses it; hold one
        # open the whole time, as that would stall a single-threaded server.
        port = int(url.rsplit(":", 1)[1].strip("/"))
        seen["idle"] = socket.create_connection(("127.0.0.1", port))
        page = urllib.request.urlopen(url, timeout=5).read().decode()
        action = html.unescape(re.search(r'action="([^"]+)"', page).group(1))
        manifest = json.loads(html.unescape(re.search(r'name="manifest" value="([^"]+)"', page).group(1)))
        state = action.split("state=", 1)[1]
        seen.update(action=action, manifest=manifest)
        query = callback_query(state)
        try:
            seen["status"] = urllib.request.urlopen(f"{manifest['redirect_url']}?{query}", timeout=5).status
        except urllib.error.HTTPError as e:
            seen["status"] = e.code

    return open_browser, seen


def test_the_local_server_hands_back_githubs_code():
    open_browser, seen = _fake_browser(lambda state: f"code=the-code&state={state}")

    code = gac.wait_for_code("https://github.com/settings/apps/new", "SH", open_browser,
                             say=lambda m: None, timeout_s=10)

    assert code == "the-code"
    assert seen["action"].startswith("https://github.com/settings/apps/new?state=")
    assert seen["manifest"]["redirect_url"].startswith("http://127.0.0.1:")
    assert seen["manifest"]["name"] == "SH"


def test_a_callback_without_the_right_state_is_refused():
    open_browser, seen = _fake_browser(lambda state: "code=forged&state=wrong")

    with pytest.raises(gac.AppCreateError, match="No reply from GitHub"):
        gac.wait_for_code("https://github.com/settings/apps/new", "SH", open_browser,
                          say=lambda m: None, timeout_s=0.5)
    assert seen["status"] == 400


# ---- App names are unique per GitHub instance ------------------------------
def test_app_slug_matches_githubs():
    assert gac.app_slug("ScienceHands Team Renderer") == "sciencehands-team-renderer"
    assert gac.app_slug("  SH (lab) v2 ") == "sh-lab-v2"


def _taken(*names):
    slugs = {gac.app_slug(n) for n in names}
    seen = []

    def get(url, timeout=None):
        seen.append(url)
        return type("R", (), {"status_code": 200 if url.rsplit("/", 1)[1] in slugs else 404})()

    return get, seen


def test_a_free_default_name_is_used_as_is():
    get, seen = _taken()
    assert gac.choose_name(None, ("ScienceHands",), "me", "github.com", get) == "ScienceHands"
    assert seen == ["https://api.github.com/apps/sciencehands"]


def test_a_taken_default_gets_the_owner_within_34_characters():
    get, _ = _taken("ScienceHands Team Renderer")
    defaults = ("ScienceHands Team Renderer", "ScienceHands Renderer")
    # "ScienceHands Team Renderer jdwillard19" is 38 characters: too long.
    assert gac.choose_name(None, defaults, "jdwillard19", "github.com", get) == (
        "ScienceHands Renderer jdwillard19"
    )


def test_no_free_default_asks_for_a_name():
    get, _ = _taken("ScienceHands", "ScienceHands me")
    with pytest.raises(gac.AppCreateError, match="choose one with --name"):
        gac.choose_name(None, ("ScienceHands",), "me", "github.com", get)


def test_a_taken_explicit_name_is_refused_with_its_page():
    get, _ = _taken("Mine")
    with pytest.raises(gac.AppCreateError) as error:
        gac.choose_name("Mine", ("ScienceHands",), "me", "github.com", get)
    assert "https://github.com/apps/mine" in str(error.value)
    assert "unique across all of github.com, not per account" in str(error.value)


def test_a_failed_lookup_counts_as_free():
    def get(url, timeout=None):
        raise gac.requests.ConnectionError("offline")

    assert not gac.name_taken("ScienceHands", "github.com", get)


def test_gh_login_is_best_effort():
    import subprocess

    ok = lambda argv, **k: subprocess.CompletedProcess(argv, 0, stdout="me\n", stderr="")
    bad = lambda argv, **k: subprocess.CompletedProcess(argv, 1, stdout="", stderr="no")

    def missing(argv, **k):
        raise FileNotFoundError("gh")

    assert gac.gh_login("github.com", ok) == "me"
    assert gac.gh_login("github.com", bad) is None
    assert gac.gh_login("github.com", missing) is None
