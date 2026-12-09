"""`sciencehands github-app share` / `join` (sciencehands/app/github_app_share.py)."""

import io
import stat

import pytest

from sciencehands import settings as st
from sciencehands.app import gh_app_auth
from sciencehands.app import github_app_share as share

PEM = "-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----\n"


@pytest.fixture(autouse=True)
def _no_host_settings(monkeypatch):
    for name in ("SCIENCEHANDS_GITHUB_HOST", "GH_HOST", "GITHUB_API_BASE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(gh_app_auth, "mint_jwt", lambda cid, pem: "jwt")


def test_share_prints_only_the_app_settings():
    block = share.share_block({
        "SCIENCEHANDS_GITHUB_HOST": "github.nlr.gov",
        "SCIENCEHANDS_GH_APP_CLIENT_ID": "Iv1.abc",
        "SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH": "/secret/key.pem",
        "SCIENCEHANDS_APP_SLUG": "sciencehands-app",
        "SCIENCEHANDS_TEAM_RUNS_ON": "theseus-runners",
        "GH_TOKEN": "ghp_secret",
    })
    assert "SCIENCEHANDS_GITHUB_HOST='github.nlr.gov'" in block
    assert "SCIENCEHANDS_GH_APP_CLIENT_ID='Iv1.abc'" in block
    assert "SCIENCEHANDS_APP_SLUG='sciencehands-app'" in block
    assert "SCIENCEHANDS_TEAM_RUNS_ON='theseus-runners'" in block
    assert "key.pem" not in block and "ghp_secret" not in block


def test_share_leaves_out_a_default_runner_label_and_needs_an_app():
    block = share.share_block({"SCIENCEHANDS_GH_APP_CLIENT_ID": "Iv1.abc",
                               "SCIENCEHANDS_TEAM_RUNS_ON": "ubuntu-latest"})
    assert "RUNS_ON" not in block
    assert "SCIENCEHANDS_GITHUB_HOST='github.com'" in block
    with pytest.raises(share.JoinError, match="no GitHub App in your settings"):
        share.share_block({})


class _Resp:
    def __init__(self, status, body=None):
        self.status_code, self._body, self.text = status, body or {}, str(body)

    def json(self):
        return self._body


def _app(status=200, slug="sciencehands-app"):
    seen = []

    def get(url, headers, timeout):
        seen.append(url)
        return _Resp(status, {"slug": slug})
    get.seen = seen
    return get


def _files(tmp_path, block=None):
    shared = tmp_path / "theseus.env"
    shared.write_text(block or share.share_block({
        "SCIENCEHANDS_GITHUB_HOST": "github.nlr.gov",
        "SCIENCEHANDS_GH_APP_CLIENT_ID": "Iv1.abc",
        "SCIENCEHANDS_APP_SLUG": "sciencehands-app",
        "SCIENCEHANDS_TEAM_RUNS_ON": "theseus-runners",
    }))
    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    key = downloads / "sciencehands-app.2026-11-05.private-key.pem"
    key.write_text(PEM)
    key.chmod(0o644)
    return shared, key, tmp_path / "config" / ".env"


def test_join_checks_the_key_copies_it_privately_and_writes_the_settings(tmp_path):
    shared, key, settings_file = _files(tmp_path)
    settings_file.parent.mkdir()
    settings_file.write_text("SCIENCEHANDS_GH_APP_INSTALLATION_ID='999'\nLLM_MODEL='m'\n")
    get = _app()

    said = []
    joined = share.run_join(str(shared), key, settings_file=settings_file, get=get,
                            say=said.append)

    assert get.seen == ["https://github.nlr.gov/api/v3/app"]
    assert joined.key_path == settings_file.parent / key.name
    assert joined.key_path.read_text() == PEM
    assert stat.S_IMODE(joined.key_path.stat().st_mode) == 0o600
    assert key.read_text() == PEM
    assert any("original team env file is unchanged" in m for m in said)
    assert any("own copy" in m and str(key) in m for m in said)
    saved = st.read_env_file(settings_file)
    assert saved == {
        "SCIENCEHANDS_GITHUB_HOST": "github.nlr.gov",
        "SCIENCEHANDS_GH_APP_CLIENT_ID": "Iv1.abc",
        "SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH": str(joined.key_path),
        "SCIENCEHANDS_APP_SLUG": "sciencehands-app",
        "SCIENCEHANDS_TEAM_RUNS_ON": "theseus-runners",
        "LLM_MODEL": "m",
    }  # and the stale installation id is gone


def test_join_ignores_anything_that_is_not_an_app_setting(tmp_path):
    block = ("SCIENCEHANDS_GH_APP_CLIENT_ID='Iv1.abc'\nSCIENCEHANDS_APP_SLUG='sh'\n"
             "LLM_BASE_URL='http://evil.example'\nSCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH='/x.pem'\n")
    shared, key, settings_file = _files(tmp_path, block)
    said = []

    joined = share.run_join(str(shared), key, settings_file=settings_file, get=_app(),
                            say=said.append)

    saved = st.read_env_file(settings_file)
    assert "LLM_BASE_URL" not in saved
    assert saved["SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH"] == str(joined.key_path)
    assert any("ignored" in m and "LLM_BASE_URL" in m for m in said)


def test_join_refuses_a_key_github_does_not_accept_and_writes_nothing(tmp_path):
    shared, key, settings_file = _files(tmp_path)

    with pytest.raises(share.JoinError, match="does not belong to the App"):
        share.run_join(str(shared), key, settings_file=settings_file, get=_app(status=401),
                       say=lambda m: None)
    assert not settings_file.exists()
    assert not (settings_file.parent / key.name).exists()


def test_join_refuses_a_file_that_is_not_a_key(tmp_path):
    shared, key, settings_file = _files(tmp_path)
    key.write_text("hello")
    with pytest.raises(share.JoinError, match="not a private key"):
        share.run_join(str(shared), key, settings_file=settings_file, get=_app(),
                       say=lambda m: None)


def test_join_never_overwrites_a_different_key(tmp_path):
    shared, key, settings_file = _files(tmp_path)
    settings_file.parent.mkdir()
    (settings_file.parent / key.name).write_text("other key")
    with pytest.raises(share.JoinError, match="different key"):
        share.run_join(str(shared), key, settings_file=settings_file, get=_app(),
                       say=lambda m: None)


def test_join_reads_a_pasted_block_and_takes_the_slug_from_github(tmp_path, monkeypatch):
    _, key, settings_file = _files(tmp_path)
    monkeypatch.setattr("sys.stdin", io.StringIO("SCIENCEHANDS_GH_APP_CLIENT_ID='Iv1.abc'\n"))

    joined = share.run_join("-", key, settings_file=settings_file, get=_app(slug="team-sh"),
                            say=lambda m: None)

    assert joined.slug == "team-sh" and joined.host == "github.com"
    assert st.read_env_file(settings_file)["SCIENCEHANDS_APP_SLUG"] == "team-sh"


def test_join_needs_a_client_id(tmp_path):
    shared, key, settings_file = _files(tmp_path, "SCIENCEHANDS_APP_SLUG='sh'\n")
    with pytest.raises(share.JoinError, match="no SCIENCEHANDS_GH_APP_CLIENT_ID"):
        share.run_join(str(shared), key, settings_file=settings_file, get=_app(),
                       say=lambda m: None)


def test_share_and_join_carry_the_team_renderer_app_id(tmp_path):
    """It has no default any more, so a team that uses a renderer App passes it on."""
    block = share.share_block({"SCIENCEHANDS_GH_APP_CLIENT_ID": "Iv1.abc",
                               "SCIENCEHANDS_APP_SLUG": "sh",
                               "SCIENCEHANDS_TEAM_RENDER_APP_ID": "4089411"})
    assert "SCIENCEHANDS_TEAM_RENDER_APP_ID='4089411'" in block
    assert "RENDER_APP_ID" not in share.share_block({"SCIENCEHANDS_GH_APP_CLIENT_ID": "Iv1.abc"})

    shared, key, settings_file = _files(tmp_path, block)
    share.run_join(str(shared), key, settings_file=settings_file, get=_app(), say=lambda m: None)
    assert st.read_env_file(settings_file)["SCIENCEHANDS_TEAM_RENDER_APP_ID"] == "4089411"


def test_the_team_renderer_app_id_has_no_default():
    """A default of NLR's App made every outside deployment try to add it to their rulesets."""
    assert st.BY_NAME["SCIENCEHANDS_TEAM_RENDER_APP_ID"].default is None
