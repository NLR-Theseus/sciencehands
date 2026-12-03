"""Unit tests for GitHub App installation-token auth.

Hermetic: generates a throwaway RSA key in-process and stubs the GitHub HTTP
calls, so no App, network, or .pem is needed. Covers JWT claim shape, the
JWT→installation-token exchange, caching/refresh-before-expiry, env wiring, and
the atomic token-file publish (whose rename semantics agent containers rely on).
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from sciencehands.app import gh_app_auth as auth


@pytest.fixture
def token_refresh_repro():
    import runpy

    return runpy.run_path(str(Path(__file__).with_name("reproduce_token_refresh.py")))


def test_token_refresh_repro_requires_explicit_opt_in(token_refresh_repro):
    with pytest.raises(SystemExit) as error:
        token_refresh_repro["main"](["--repo", "owner/repo"])
    assert error.value.code == 2


@pytest.mark.parametrize("message", ["network unavailable", "repository not found"])
def test_token_refresh_repro_rejects_unrelated_failures(
    token_refresh_repro, monkeypatch, message
):
    import subprocess

    monkeypatch.setattr(
        subprocess, "run",
        lambda *args, **kwargs: subprocess.CompletedProcess([], 1, message),
    )
    with pytest.raises(RuntimeError, match="not an authentication failure"):
        token_refresh_repro["probe"]("stale", ["git", "fetch"], {}, expect_auth_failure=True)


def test_token_refresh_repro_rotates_revokes_and_recovers(
    token_refresh_repro, monkeypatch, tmp_path
):
    events = []
    minted = iter(["token-A", "token-B"])
    manager = type("Manager", (), {"current": lambda self, **kwargs: next(minted)})()
    monkeypatch.setattr(auth.InstallationTokenManager, "from_env", lambda **kwargs: manager)

    def fake_probe(label, command, env, **kwargs):
        events.append((label, env["GH_TOKEN"], kwargs.get("expect_auth_failure", False)))

    def fake_revoke(token):
        assert (tmp_path / "auth" / "gh_token").read_text() == "token-B"
        events.append(("revoke", token, False))

    namespace = token_refresh_repro["reproduce"].__globals__
    monkeypatch.setitem(namespace, "probe", fake_probe)
    monkeypatch.setitem(namespace, "revoke", fake_revoke)
    assert token_refresh_repro["reproduce"]("owner/repo", tmp_path) == 0
    assert ("revoke", "token-A", False) in events
    assert ("stale gh", "token-A", True) in events
    assert ("fresh gh", "token-B", False) in events
    assert events[-1] == ("revoke", "token-B", False)


@pytest.mark.parametrize(
    ("failure_label", "expected_revocations"),
    [("initial clone", ["token-A"]), ("replacement token is valid", ["token-A", "token-B"])],
)
def test_token_refresh_repro_cleans_up_on_failure(
    token_refresh_repro, monkeypatch, tmp_path, failure_label, expected_revocations
):
    minted = iter(["token-A", "token-B"])
    manager = type("Manager", (), {"current": lambda self, **kwargs: next(minted)})()
    monkeypatch.setattr(auth.InstallationTokenManager, "from_env", lambda **kwargs: manager)
    revocations = []

    def fake_probe(label, command, env, **kwargs):
        if label == failure_label:
            raise RuntimeError("injected failure")

    namespace = token_refresh_repro["reproduce"].__globals__
    monkeypatch.setitem(namespace, "probe", fake_probe)
    monkeypatch.setitem(namespace, "revoke", revocations.append)
    with pytest.raises(RuntimeError, match="injected failure"):
        token_refresh_repro["reproduce"]("owner/repo", tmp_path)
    assert revocations == expected_revocations


@pytest.fixture(scope="module")
def rsa_keypair():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    public_pem = key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode()
    return private_pem, public_pem


class _Resp:
    def __init__(self, status_code, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text

    def json(self):
        return self._payload


# ---- JWT ------------------------------------------------------------------
def test_mint_jwt_claims(rsa_keypair):
    import jwt as pyjwt

    private_pem, public_pem = rsa_keypair
    token = auth.mint_jwt("Iv23test", private_pem)
    claims = pyjwt.decode(token, public_pem, algorithms=["RS256"],
                          options={"verify_exp": True})
    assert claims["iss"] == "Iv23test"
    # iat is backdated for clock skew; exp stays under GitHub's 10-minute ceiling.
    now = int(time.time())
    assert claims["iat"] <= now - 59
    assert 0 < claims["exp"] - now <= 600


def test_mint_jwt_bad_key_raises():
    with pytest.raises(auth.GhAppAuthError, match="could not sign App JWT"):
        auth.mint_jwt("Iv23test", "-----BEGIN PRIVATE KEY-----\nnope\n-----END PRIVATE KEY-----")


# ---- installation lookup + token exchange ---------------------------------
def test_resolve_installation_id(monkeypatch):
    seen = {}

    def fake_get(url, headers=None, timeout=None):
        seen["url"] = url
        seen["auth"] = headers["Authorization"]
        return _Resp(200, {"id": 4242})

    monkeypatch.setattr(auth.requests, "get", fake_get)
    assert auth.resolve_installation_id("JWT", "o/r") == 4242
    assert seen["url"].endswith("/repos/o/r/installation")
    assert seen["auth"] == "Bearer JWT"


def test_resolve_installation_id_not_installed(monkeypatch):
    # The installation lookup 404s; GET /app names the App and its owner.
    def fake_get(url, headers=None, timeout=None):
        if url.endswith("/app"):
            return _Resp(200, {"slug": "sh-bot", "owner": {"login": "o"}})
        return _Resp(404, text="Not Found")

    monkeypatch.delenv("SCIENCEHANDS_GITHUB_HOST", raising=False)
    monkeypatch.setattr(auth.requests, "get", fake_get)
    with pytest.raises(auth.GhAppAuthError) as error:
        auth.resolve_installation_id("JWT", "o/r")
    msg = str(error.value)
    assert "GitHub App 'sh-bot' is not installed on o/r" in msg
    assert "https://github.com/apps/sh-bot/installations/new" in msg
    assert "sciencehands github-app check --repo o/r" in msg
    assert "belongs to" not in msg  # same owner: no private-App note


def test_resolve_installation_id_not_installed_other_owner(monkeypatch):
    def fake_get(url, headers=None, timeout=None):
        if url.endswith("/app"):
            return _Resp(200, {"slug": "sh-bot", "owner": {"login": "lab-org"}})
        return _Resp(404, text="Not Found")

    monkeypatch.setattr(auth.requests, "get", fake_get)
    with pytest.raises(auth.GhAppAuthError) as error:
        auth.resolve_installation_id("JWT", "me/r")
    msg = str(error.value)
    assert "The App belongs to lab-org" in msg
    assert "sciencehands github-app create" in msg


def test_resolve_installation_id_not_installed_honors_api_base(monkeypatch):
    # GITHUB_API_BASE redirects both calls; the install link still uses the host.
    seen = []

    def fake_get(url, headers=None, timeout=None):
        seen.append(url)
        if url.endswith("/app"):
            return _Resp(200, {"slug": "sh-bot", "owner": {"login": "o"}})
        return _Resp(404, text="Not Found")

    monkeypatch.setenv("SCIENCEHANDS_GITHUB_HOST", "ghe.example.com")
    monkeypatch.setenv("GITHUB_API_BASE", "https://proxy.example.com/gh/")
    monkeypatch.setattr(auth.requests, "get", fake_get)
    with pytest.raises(auth.GhAppAuthError) as error:
        auth.resolve_installation_id("JWT", "o/r")
    assert seen == [
        "https://proxy.example.com/gh/repos/o/r/installation",
        "https://proxy.example.com/gh/app",
    ]
    assert "https://ghe.example.com/github-apps/sh-bot/installations/new" in str(error.value)


def test_resolve_installation_id_not_installed_app_lookup_fails(monkeypatch):
    monkeypatch.setattr(auth.requests, "get", lambda *a, **k: _Resp(404, text="Not Found"))
    with pytest.raises(auth.GhAppAuthError) as error:
        auth.resolve_installation_id("JWT", "o/r")
    msg = str(error.value)
    assert msg.startswith("The GitHub App is not installed on o/r")
    assert "installations/new" not in msg


def test_resolve_installation_id_rejects_bad_slug():
    with pytest.raises(auth.GhAppAuthError, match="expected owner/repo"):
        auth.resolve_installation_id("JWT", "not-a-slug")


def test_mint_installation_token(monkeypatch):
    monkeypatch.setattr(
        auth.requests, "post",
        lambda *a, **k: _Resp(201, {"token": "ghs_abc", "expires_at": "2099-01-01T00:00:00Z"}),
    )
    token, expires_at = auth.mint_installation_token("JWT", 4242)
    assert token == "ghs_abc"
    assert expires_at > time.time()


def test_mint_installation_token_error(monkeypatch):
    monkeypatch.setattr(auth.requests, "post", lambda *a, **k: _Resp(403, text="Forbidden"))
    with pytest.raises(auth.GhAppAuthError, match="could not mint installation token"):
        auth.mint_installation_token("JWT", 4242)


def test_expiry_falls_back_when_missing(monkeypatch):
    monkeypatch.setattr(auth.requests, "post", lambda *a, **k: _Resp(201, {"token": "ghs_x"}))
    _, expires_at = auth.mint_installation_token("JWT", 1)
    assert expires_at > time.time() + 60  # still rotates, just on a default clock


# ---- manager: caching + refresh -------------------------------------------
def _manager(rsa_keypair, monkeypatch, tokens=("ghs_1", "ghs_2"), ttl_s=3600, **kw):
    private_pem, _ = rsa_keypair
    minted = iter(tokens)
    monkeypatch.setattr(auth.requests, "get", lambda *a, **k: _Resp(200, {"id": 99}))
    monkeypatch.setattr(
        auth.requests, "post",
        lambda *a, **k: _Resp(201, {
            "token": next(minted),
            "expires_at": _iso(time.time() + ttl_s),
        }),
    )
    return auth.InstallationTokenManager(
        client_id="Iv23test", private_key_pem=private_pem, repo="o/r", **kw
    )


def _iso(ts):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_manager_caches_token(rsa_keypair, monkeypatch):
    mgr = _manager(rsa_keypair, monkeypatch)
    assert mgr.current() == "ghs_1"
    assert mgr.current() == "ghs_1"  # cached — no second mint
    assert mgr.installation_id == 99  # resolved once from the repo


def test_manager_refreshes_near_expiry(rsa_keypair, monkeypatch):
    # Token that expires inside the refresh margin must be re-minted on next use.
    mgr = _manager(rsa_keypair, monkeypatch, ttl_s=60, refresh_margin_s=600)
    assert mgr.current() == "ghs_1"
    assert mgr.current() == "ghs_2"


def test_manager_force_refresh(rsa_keypair, monkeypatch):
    mgr = _manager(rsa_keypair, monkeypatch)
    assert mgr.current() == "ghs_1"
    assert mgr.current(force=True) == "ghs_2"


def test_manager_on_rotate_callback(rsa_keypair, monkeypatch):
    seen = []
    mgr = _manager(rsa_keypair, monkeypatch, on_rotate=seen.append)
    mgr.current()
    mgr.current(force=True)
    assert seen == ["ghs_1", "ghs_2"]


def test_manager_rotate_callback_failure_is_not_fatal(rsa_keypair, monkeypatch):
    def boom(_token):
        raise RuntimeError("publish failed")

    mgr = _manager(rsa_keypair, monkeypatch, on_rotate=boom)
    assert mgr.current() == "ghs_1"  # auth still succeeds


# ---- env wiring -----------------------------------------------------------
def test_from_env_returns_none_when_unconfigured(monkeypatch):
    for k in ("SCIENCEHANDS_GH_APP_CLIENT_ID", "SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH"):
        monkeypatch.delenv(k, raising=False)
    assert auth.InstallationTokenManager.from_env(repo="o/r") is None


def test_from_env_reads_key_path_and_installation(monkeypatch, rsa_keypair, tmp_path: Path):
    private_pem, _ = rsa_keypair
    pem_file = tmp_path / "key.pem"
    pem_file.write_text(private_pem)
    monkeypatch.setenv("SCIENCEHANDS_GH_APP_CLIENT_ID", "Iv23test")
    monkeypatch.setenv("SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH", str(pem_file))
    monkeypatch.setenv("SCIENCEHANDS_GH_APP_INSTALLATION_ID", "777")
    mgr = auth.InstallationTokenManager.from_env(repo="o/r")
    assert mgr is not None and mgr.installation_id == 777


def test_from_env_reads_key_path(monkeypatch, rsa_keypair, tmp_path: Path):
    private_pem, _ = rsa_keypair
    pem_file = tmp_path / "key.pem"
    pem_file.write_text(private_pem)
    monkeypatch.setenv("SCIENCEHANDS_GH_APP_CLIENT_ID", "Iv23test")
    monkeypatch.setenv("SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH", str(pem_file))
    mgr = auth.InstallationTokenManager.from_env(repo="o/r")
    assert mgr is not None and "PRIVATE KEY" in mgr.private_key_pem


def test_from_env_missing_key_path_raises(monkeypatch):
    monkeypatch.setenv("SCIENCEHANDS_GH_APP_CLIENT_ID", "Iv23test")
    monkeypatch.setenv("SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH", "/nope/missing.pem")
    with pytest.raises(auth.GhAppAuthError, match="not found"):
        auth.InstallationTokenManager.from_env(repo="o/r")


# ---- token file publish ---------------------------------------------------
def test_write_token_file_atomic_and_private(tmp_path: Path):
    target = tmp_path / "auth" / "gh_token"
    auth.write_token_file(target, "ghs_first")
    assert target.read_text() == "ghs_first"
    assert oct(target.stat().st_mode)[-3:] == "600"

    auth.write_token_file(target, "ghs_second")  # rotation overwrites in place
    assert target.read_text() == "ghs_second"
    # No temp files left behind (agents glob this directory).
    assert [p.name for p in target.parent.iterdir()] == ["gh_token"]


# ---- token resolution precedence (what agents actually call) --------------
def test_publish_agent_token_private_host_and_readable_container(tmp_path: Path):
    directory = tmp_path / "auth"
    directory.mkdir(mode=0o755)
    for token in ("ghs_first", "ghs_rotated"):
        auth.publish_agent_token(directory, token)
        assert directory.stat().st_mode & 0o777 == 0o700
        assert (directory / "gh_token").stat().st_mode & 0o777 == 0o600
        container = directory / "container"
        assert container.stat().st_mode & 0o777 == 0o755
        assert (container / "gh_token").stat().st_mode & 0o777 == 0o644
        assert (directory / "gh_token").read_text() == token
        assert (container / "gh_token").read_text() == token
        assert sorted(p.name for p in directory.iterdir()) == ["container", "gh_token"]
        assert [p.name for p in container.iterdir()] == ["gh_token"]


def test_load_github_token_prefers_rotating_file(monkeypatch, tmp_path: Path):
    """The file must win over env: env is a container-start snapshot that goes
    stale once the installation token rotates."""
    from sciencehands import github

    token_file = tmp_path / "gh_token"
    token_file.write_text("ghs_fresh\n")
    monkeypatch.setenv(github.GH_TOKEN_FILE_ENV, str(token_file))
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_stale_snapshot")
    monkeypatch.setenv("GH_TOKEN", "ghp_stale_snapshot")
    assert github.load_github_token() == "ghs_fresh"


def test_load_github_token_falls_back_to_env_without_file(monkeypatch, tmp_path: Path):
    from sciencehands import github

    monkeypatch.setenv(github.GH_TOKEN_FILE_ENV, str(tmp_path / "absent"))
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_pat")
    monkeypatch.setenv("GH_TOKEN", "ghp_pat")
    assert github.load_github_token() == "ghp_pat"


def test_load_github_token_ignores_empty_file(monkeypatch, tmp_path: Path):
    from sciencehands import github

    empty = tmp_path / "gh_token"
    empty.write_text("   \n")
    monkeypatch.setenv(github.GH_TOKEN_FILE_ENV, str(empty))
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_pat")
    monkeypatch.setenv("GH_TOKEN", "ghp_pat")
    assert github.load_github_token() == "ghp_pat"


def test_load_github_token_sees_rotation(monkeypatch, tmp_path: Path):
    """Simulate the daemon rotating the token under a long-lived agent."""
    from sciencehands import github

    token_file = tmp_path / "gh_token"
    monkeypatch.setenv(github.GH_TOKEN_FILE_ENV, str(token_file))
    auth.write_token_file(token_file, "ghs_hour1")
    assert github.load_github_token() == "ghs_hour1"
    auth.write_token_file(token_file, "ghs_hour2")  # atomic rename, same dir
    assert github.load_github_token() == "ghs_hour2"


# ---- gh CLI token injection ----------------------------------------------
# The CLI reads GH_TOKEN/GITHUB_TOKEN from its environment, which is a
# container-start snapshot that secrets.env can override with a different
# identity. gh() must pass the *resolved* token so CLI-created objects (issues,
# sub-issues, assignments) are authored by the same identity as API calls.
def test_gh_cli_uses_resolved_token_over_stale_env(monkeypatch):
    from sciencehands import github as g

    captured = {}

    def fake_run(cmd, cwd=None, timeout=120, env=None, quiet=False):
        captured["cmd"] = cmd
        captured["env"] = env
        class R:
            returncode, stdout, stderr = 0, "", ""
        return R()

    monkeypatch.setattr(g, "run", fake_run)
    monkeypatch.setattr(g, "load_github_token", lambda: "ghs_app_token")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_stale_user_pat")
    monkeypatch.setenv("GH_TOKEN", "ghp_stale_user_pat")

    g.gh(["issue", "create", "--title", "x"])
    assert captured["cmd"][:2] == ["gh", "issue"]
    assert captured["env"]["GH_TOKEN"] == "ghs_app_token"
    assert captured["env"]["GITHUB_TOKEN"] == "ghs_app_token"


@pytest.mark.parametrize("explicit", [{"GH_TOKEN": "admin"}, {}])
def test_gh_cli_preserves_explicit_env_without_mutating_caller(monkeypatch, explicit):
    from sciencehands import github

    captured = {}
    original = explicit.copy()
    monkeypatch.setattr(github, "load_github_token", lambda: pytest.fail("Explicit env must not resolve a token"))
    monkeypatch.setattr(github, "run", lambda *args, **kwargs: captured.update(kwargs))
    github.gh(["auth", "status"], env=explicit)
    assert explicit == original
    assert captured["env"] == original


@pytest.mark.parametrize(
    ("container", "wrapped", "explicit", "expected"),
    [(True, True, True, True), (False, True, True, False),
     (True, False, True, False), (True, True, False, False)],
)
def test_gh_cli_warns_only_for_explicit_env_through_container_wrapper(
    monkeypatch, container, wrapped, explicit, expected
):
    import warnings

    from sciencehands import github

    monkeypatch.setattr(Path, "exists", lambda path: str(path) == "/.dockerenv" and container)
    binary = "/home/openhands/.sciencehands/bin/gh" if wrapped else "/usr/bin/gh"
    monkeypatch.setattr(github.shutil, "which", lambda *args, **kwargs: binary)
    monkeypatch.setattr(github, "load_github_token", lambda: "rotated")
    monkeypatch.setattr(github, "run", lambda *args, **kwargs: None)
    with warnings.catch_warnings(record=True) as captured:
        warnings.simplefilter("always")
        github.gh(["auth", "status"], env={"GH_TOKEN": "admin"} if explicit else None)
    assert bool(captured) is expected
    if expected:
        assert "overrides explicit GitHub credentials" in str(captured[0].message)
        assert "admin" not in str(captured[0].message)


def test_gh_cli_inherits_env_when_no_token(monkeypatch):
    """No resolvable token → inherit the environment (previous behavior)."""
    from sciencehands import github as g

    captured = {}

    def fake_run(cmd, cwd=None, timeout=120, env=None, quiet=False):
        captured["env"] = env
        class R:
            returncode, stdout, stderr = 0, "", ""
        return R()

    monkeypatch.setattr(g, "run", fake_run)
    monkeypatch.setattr(g, "load_github_token", lambda: None)
    g.gh(["auth", "status"])
    assert captured["env"] is None


def test_a_pinned_installation_of_another_app_falls_back_to_the_repos(rsa_keypair, monkeypatch, capsys):
    """A stale SCIENCEHANDS_GH_APP_INSTALLATION_ID must not break a newly created App."""
    private_pem, _ = rsa_keypair

    def post(url, headers=None, timeout=None):
        if "/installations/1/" in url:
            return _Resp(404, text="Not Found")
        return _Resp(201, {"token": "ghs_new", "expires_at": _iso(time.time() + 3600)})

    monkeypatch.setattr(auth.requests, "post", post)
    monkeypatch.setattr(auth.requests, "get", lambda *a, **k: _Resp(200, {"id": 99}))
    mgr = auth.InstallationTokenManager(client_id="Iv1", private_key_pem=private_pem,
                                        repo="o/r", installation_id=1)

    assert mgr.current() == "ghs_new"
    assert mgr.installation_id == 99
    assert "INSTALLATION_ID=1 is not an installation of this App" in capsys.readouterr().out


def test_a_stale_pinned_installation_without_a_repo_still_fails(rsa_keypair, monkeypatch):
    private_pem, _ = rsa_keypair
    monkeypatch.setattr(auth.requests, "post", lambda *a, **k: _Resp(404, text="Not Found"))
    mgr = auth.InstallationTokenManager(client_id="Iv1", private_key_pem=private_pem,
                                        installation_id=1)

    with pytest.raises(auth.InstallationNotFound):
        mgr.current()


@pytest.mark.parametrize(
    "status, text, match",
    [
        # What github.com and Enterprise Server answer (checked against both).
        (404, '{"message":"Integration not found"}', "has no GitHub App with Client ID Iv1.x"),
        (401, '{"message":"A JSON web token could not be decoded"}',
         "rejected the private key: it does not belong to the App with Client ID Iv1.x"),
    ],
)
def test_verify_app_says_which_credential_is_wrong(monkeypatch, status, text, match):
    monkeypatch.setenv("SCIENCEHANDS_GITHUB_HOST", "github.nlr.gov")
    seen = []

    def get(url, headers=None, timeout=None):
        seen.append(url)
        return _Resp(status, text=text)

    with pytest.raises(auth.AppCredentialsError, match=match) as err:
        auth.verify_app("JWT", "Iv1.x", get=get)
    assert "github.nlr.gov" in str(err.value)
    assert seen == ["https://github.nlr.gov/api/v3/app"]


def test_verify_app_returns_the_app_and_honours_an_explicit_host():
    seen = []

    def get(url, headers=None, timeout=None):
        seen.append(url)
        return _Resp(200, {"slug": "sh"})

    assert auth.verify_app("JWT", "Iv1.x", get=get, host="github.com") == {"slug": "sh"}
    assert seen == ["https://api.github.com/app"]
