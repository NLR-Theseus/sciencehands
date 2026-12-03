"""End-to-end test of the daemon's GitHub auth setup (``app.py::setup_github_auth``).

Exercises the App-auth path as a whole rather than a single function: mint →
publish to ``os.environ`` → publish to the bind-mounted auth dir → re-mint inside
the refresh margin → and, without App settings, the pre-minted installation
token (CI) that has to clear a stale App token file, while a personal token is
refused. Complements ``tests/test_gh_app_auth.py``, which unit-tests the pieces.

Hermetic: a throwaway RSA key is generated in-process, written only to the test
temporary directory, and the GitHub HTTP calls are stubbed, so no real App,
network, or checked-in .pem is needed. Deliberately *not* marked ``integration``
— this repo reserves that marker for tests that hit real services, and those are
deselected by default.
"""


from __future__ import annotations

import os

import pytest
import time
from datetime import datetime, timedelta, timezone

from sciencehands.app import gh_app_auth as auth
from sciencehands.app.app import setup_github_auth


def _throwaway_pem() -> str:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()


class _Resp:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = ""

    def json(self):
        return self._payload


def _iso_in(seconds: int) -> str:
    at = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def test_app_auth_publishes_rotates_and_refuses_to_run_without_an_app(tmp_path, monkeypatch):
    minted: list[str] = []

    def fake_post(url, headers=None, timeout=None):
        assert url.endswith("/app/installations/4242/access_tokens")
        minted.append(f"ghs_{len(minted) + 1}")
        return _Resp(201, {"token": minted[-1], "expires_at": _iso_in(3600)})

    def fake_get(url, headers=None, timeout=None):
        assert url.endswith("/repos/o/r/installation")
        return _Resp(200, {"id": 4242})

    monkeypatch.setattr(auth.requests, "post", fake_post)
    monkeypatch.setattr(auth.requests, "get", fake_get)

    auth_dir = tmp_path / "auth"
    token_file = auth_dir / "gh_token"
    container_token = auth_dir / "container" / "gh_token"
    pem_file = tmp_path / "app.pem"
    pem_file.write_text(_throwaway_pem())
    monkeypatch.setenv("SCIENCEHANDS_AUTH_DIR", str(auth_dir))
    monkeypatch.setenv("SCIENCEHANDS_GH_APP_CLIENT_ID", "Iv23test")
    monkeypatch.setenv("SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH", str(pem_file))
    monkeypatch.setenv("SCIENCEHANDS_APP_SLUG", "sciencehands-app")
    monkeypatch.delenv("SCIENCEHANDS_GH_APP_INSTALLATION_ID", raising=False)
    # setup_github_auth assigns these directly. setenv rather than delenv: with
    # raising=False monkeypatch records no undo entry for a var that wasn't set,
    # so the assignments would leak out of the test and poison
    # load_github_token() elsewhere in the suite.
    monkeypatch.setenv("GH_TOKEN", "")
    monkeypatch.setenv("GITHUB_TOKEN", "")

    # --- 1. the minted token reaches both env and the shared auth dir --------
    token, mgr = setup_github_auth("o/r")
    assert mgr is not None
    assert token == "ghs_1"
    assert os.environ["GH_TOKEN"] == "ghs_1"
    assert os.environ["GITHUB_TOKEN"] == "ghs_1"
    assert mgr.installation_id == 4242  # resolved from the repo, not configured
    assert token_file.read_text() == "ghs_1"
    # The host token stays private; only the inner directory is mounted.
    assert token_file.stat().st_mode & 0o777 == 0o600
    assert auth_dir.stat().st_mode & 0o777 == 0o700
    assert container_token.stat().st_mode & 0o777 == 0o644
    assert container_token.read_text() == "ghs_1"
    assert not (auth_dir / ".gh_token.tmp").exists()

    rotations: list[str] = []
    publish = mgr.on_rotate

    def _observed_publish(tok: str) -> None:
        rotations.append(tok)
        publish(tok)

    mgr.on_rotate = _observed_publish

    # --- 2. a still-valid token is reused: no re-mint, no callback -----------
    assert mgr.current() == "ghs_1"
    assert minted == ["ghs_1"]
    assert rotations == []

    # What a *file*-level bind mount would pin. Held open across the rotation
    # below to prove the publish is a rename and not an in-place rewrite.
    stale_handle = open(token_file)

    # --- 3. inside the refresh margin, a rotation republishes everywhere -----
    mgr._expires_at = time.time() + mgr.refresh_margin_s - 1
    assert mgr.current() == "ghs_2"
    assert minted == ["ghs_1", "ghs_2"]
    assert rotations == ["ghs_2"]  # fired exactly once, on the rotation
    assert container_token.read_text() == "ghs_2"
    assert os.environ["GH_TOKEN"] == "ghs_2"
    assert os.environ["GITHUB_TOKEN"] == "ghs_2"
    assert token_file.read_text() == "ghs_2"
    assert not (auth_dir / ".gh_token.tmp").exists()

    # The old inode is intact and still holds ghs_1: os.replace swapped the file
    # rather than truncating it, which is why the *directory* must be mounted —
    # a file mount would leave agents reading ghs_1 forever.
    stale_handle.seek(0)
    assert stale_handle.read() == "ghs_1"
    stale_handle.close()

    # --- 4. without an App there is no personal-token fallback ---------------
    monkeypatch.delenv("SCIENCEHANDS_GH_APP_CLIENT_ID")
    monkeypatch.delenv("SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH")
    monkeypatch.setenv("GH_TOKEN", "ghp_pat")

    with pytest.raises(RuntimeError, match="needs a GitHub App"):
        setup_github_auth("o/r")
    assert minted == ["ghs_1", "ghs_2"]


def _no_app(tmp_path, monkeypatch, gh_token: str):
    auth_dir = tmp_path / "auth"
    monkeypatch.setenv("SCIENCEHANDS_AUTH_DIR", str(auth_dir))
    for name in (
        "SCIENCEHANDS_GH_APP_CLIENT_ID",
        "SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH",
        "SCIENCEHANDS_GH_APP_INSTALLATION_ID",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GH_TOKEN", gh_token)
    monkeypatch.setenv("GITHUB_TOKEN", "")
    return auth_dir / "gh_token"


def test_preminted_installation_token_is_used_without_app_settings(tmp_path, monkeypatch):
    # CI mints the test App's token in the workflow and passes only GH_TOKEN.
    token_file = _no_app(tmp_path, monkeypatch, "ghs_preminted")
    # A file from an earlier App-auth run would shadow GH_TOKEN inside agent
    # containers (load_github_token reads the file first), so it must go.
    token_file.parent.mkdir(parents=True)
    token_file.write_text("ghs_stale")

    token, mgr = setup_github_auth("o/r")

    assert token == "ghs_preminted"
    assert mgr is None
    assert not token_file.exists()


@pytest.mark.parametrize("gh_token", ["", "ghp_pat", "github_pat_fine_grained", "gho_oauth"])
def test_no_app_and_no_installation_token_is_an_error(tmp_path, monkeypatch, gh_token):
    token_file = _no_app(tmp_path, monkeypatch, gh_token)
    token_file.parent.mkdir(parents=True)
    token_file.write_text("ghs_stale")

    with pytest.raises(RuntimeError, match="needs a GitHub App"):
        setup_github_auth("o/r")
    # Refusing leaves things as they were.
    assert token_file.read_text() == "ghs_stale"
