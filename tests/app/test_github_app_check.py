"""`sciencehands github-app check`: an App's permissions against the manifest (sciencehands/app/github_app_check.py)."""

import pytest

from sciencehands.app import gh_app_auth
from sciencehands.app import github_app_check as chk


@pytest.fixture(autouse=True)
def _no_host_settings(monkeypatch):
    for name in ("SCIENCEHANDS_GITHUB_HOST", "GH_HOST", "GITHUB_API_BASE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(gh_app_auth, "mint_jwt", lambda cid, pem: "jwt")


NEED = chk.needed_permissions()


def test_compare_sorts_permissions_into_missing_extra_and_mismatched():
    c = chk.compare(
        {"metadata": "read", "contents": "read", "issues": "write", "secrets": "write",
         "pull_requests": "admin"},
        {"metadata": "read", "contents": "write", "issues": "write", "pull_requests": "write",
         "discussions": "write"},
    )
    assert c.missing == {"discussions": "write"}
    assert c.weaker == {"contents": ("read", "write")}
    assert c.stronger == {"pull_requests": ("admin", "write")}
    assert c.extra == {"secrets": "write"}
    assert not c.ok and not c.minimal


class _Resp:
    def __init__(self, status, body):
        self.status_code, self._body, self.text = status, body, str(body)

    def json(self):
        return self._body


def _github(app_perms, inst_perms=None, events=(), owner_type="Organization"):
    def get(url, headers, timeout):
        assert headers["Authorization"] == "Bearer jwt"
        if url.endswith("/app"):
            return _Resp(200, {"slug": "sh", "owner": {"login": "acme", "type": owner_type},
                               "permissions": app_perms, "events": list(events)})
        if url.endswith("/installation"):
            if inst_perms is None:
                return _Resp(404, {"message": "Not Found"})
            return _Resp(200, {"id": 42, "permissions": inst_perms})
        raise AssertionError(url)
    return get


def _run(get, **kw):
    said = []
    status = chk.run_check(client_id="Iv1", private_key_pem="pem", get=get, say=said.append, **kw)
    return status, "\n".join(said)


def test_an_app_with_exactly_the_needed_set_passes():
    status, out = _run(_github(NEED))
    assert status == 0
    assert "exactly what ScienceHands needs" in out
    assert "Change them" not in out


def test_extra_permissions_and_events_are_listed_for_removal_without_failing():
    status, out = _run(_github({**NEED, "administration": "write", "codespaces": "write"},
                               events=["push"]))
    assert status == 0
    assert "REMOVE    administration: write" in out
    assert "REMOVE    codespaces: write" in out
    assert "WEBHOOK EVENTS subscribed but unused" in out
    assert "https://github.com/organizations/acme/settings/apps/sh/permissions" in out


def test_a_missing_permission_fails():
    perms = {k: v for k, v in NEED.items() if k != "workflows"}
    status, out = _run(_github(perms))
    assert status == 1
    assert "MISSING   workflows: write" in out


def test_an_installation_that_has_not_accepted_a_permission_fails():
    inst = {k: v for k, v in NEED.items() if k != "discussions"}
    status, out = _run(_github(NEED, inst), repo="acme/r")
    assert status == 1
    assert "owner must accept the change" in out
    assert "MISSING   discussions: write" in out


def test_an_installation_with_everything_passes_and_extras_are_not_its_problem():
    status, out = _run(_github({**NEED, "secrets": "write"}, {**NEED, "secrets": "write"}),
                       repo="acme/r")
    assert status == 0
    assert "Has accepted every permission" in out


def test_an_app_not_installed_on_the_repo_says_so():
    with pytest.raises(gh_app_auth.GhAppAuthError, match="not installed"):
        _run(_github(NEED, inst_perms=None), repo="acme/r")


def test_urls_follow_the_host_and_owner_type():
    assert chk.settings_url("github.com", {"slug": "sh", "owner": {"type": "User"}}) == (
        "https://github.com/settings/apps/sh/permissions")
    assert chk.settings_url(
        "github.nlr.gov", {"slug": "sh", "owner": {"login": "theseus", "type": "Organization"}}
    ) == "https://github.nlr.gov/organizations/theseus/settings/apps/sh/permissions"

    seen = []

    def get(url, headers, timeout):
        seen.append(url)
        return _github(NEED)(url, headers, timeout)

    chk.run_check(client_id="Iv1", private_key_pem="pem", host="github.nlr.gov",
                  get=get, say=lambda m: None)
    assert seen == ["https://github.nlr.gov/api/v3/app"]


def test_no_app_configured_is_an_error(monkeypatch):
    monkeypatch.delenv("SCIENCEHANDS_GH_APP_CLIENT_ID", raising=False)
    monkeypatch.delenv("SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH", raising=False)
    with pytest.raises(gh_app_auth.GhAppAuthError, match="no GitHub App configured"):
        chk.run_check(get=_github(NEED), say=lambda m: None)
