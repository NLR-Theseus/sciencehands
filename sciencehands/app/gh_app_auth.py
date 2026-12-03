"""GitHub App authentication: mint short-lived installation access tokens.

ScienceHands can authenticate either as a user (a long-lived PAT) or as a
**GitHub App installation**. App auth gives a distinct ``<slug>[bot]`` identity,
scoped permissions, higher installation rate limits, and credentials that live
one hour instead of forever.

The exchange has two steps, and the intermediate JWT is *not* usable for repo
work — a common trip-up:

    private key (.pem) ──sign(RS256)──▶ JWT  (≤10 min, app-level endpoints only)
                                        └─POST /app/installations/{id}/access_tokens
                                                    ──▶ installation token "ghs_…" (1 hour)

Only the ``ghs_…`` installation token can call repo REST/GraphQL endpoints, so
that is what becomes ``GH_TOKEN``. The durable secret is the .pem; there is no
OAuth-style refresh token — every hour you simply re-derive a new one.

``InstallationTokenManager`` owns that lifecycle: it caches the current token and
re-mints it shortly before expiry, so callers just ask for ``.current()``.

Env (see scripts/run_app.sh):
    SCIENCEHANDS_GH_APP_CLIENT_ID         the App's Client ID (or numeric App ID)
    SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH  path to the .pem file
    SCIENCEHANDS_GH_APP_INSTALLATION_ID   optional; auto-resolved from the repo
    SCIENCEHANDS_GITHUB_HOST              github.com unless set; the App endpoints
                                          follow it (see sciencehands/github_host.py)

NOTE: when running as an App, also set ``SCIENCEHANDS_APP_SLUG`` (or
``SCIENCEHANDS_BOT_LOGIN``). Installation tokens cannot call ``/user``, so
``get_self_login`` otherwise resolves to "" and the daemon stops recognizing its
own comments — which breaks self-comment filtering.
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

import requests

from sciencehands.github_host import api_base

#: Re-mint the installation token when fewer than this many seconds remain. The
#: token lives 1h; refreshing with 10 min to spare keeps long agent turns from
#: straddling an expiry.
DEFAULT_REFRESH_MARGIN_S = 600

#: JWT lifetime. GitHub's ceiling is 600s; stay under it to tolerate clock skew.
_JWT_TTL_S = 540


class GhAppAuthError(RuntimeError):
    pass


class InstallationNotFound(GhAppAuthError):
    """The installation id is not one of this App's (GitHub answers 404)."""


def mint_jwt(client_id: str, private_key_pem: str, *, ttl_s: int = _JWT_TTL_S) -> str:
    """Sign an app-level JWT (RS256) with the App's private key.

    ``iat`` is backdated 60s per GitHub's guidance so minor clock drift on the
    host can't make the token look future-dated. Authenticates ``/app/*``
    endpoints only — exchange it via :func:`mint_installation_token` for
    anything repo-scoped.
    """
    try:
        import jwt  # PyJWT
    except ImportError as e:  # pragma: no cover - dependency is declared
        raise GhAppAuthError(
            "PyJWT is required for GitHub App auth (pip install 'pyjwt[crypto]')"
        ) from e

    now = int(time.time())
    payload = {"iat": now - 60, "exp": now + ttl_s, "iss": client_id}
    try:
        return jwt.encode(payload, private_key_pem, algorithm="RS256")
    except Exception as e:  # noqa: BLE001 - surface key problems clearly
        raise GhAppAuthError(f"could not sign App JWT (check the .pem): {e}") from e


class AppCredentialsError(GhAppAuthError):
    """The Client ID and private key do not make a valid App on this host."""


def verify_app(
    jwt_token: str, client_id: str = "", get: Optional[Callable] = None, host: Optional[str] = None
) -> dict:
    """``GET /app`` as the App, so a mismatched Client ID or key says what to fix.

    Without it the first App call is the installation lookup, and a mismatch
    surfaces as "not installed" or a bare 401. What GitHub answers, on
    github.com and Enterprise Server alike:

    - 404 "Integration not found": no App with this Client ID on this host,
      typically an App registered on another GitHub instance.
    - 401 "A JSON web token could not be decoded": the Client ID is right, but
      the key belongs to some other App.
    """
    from sciencehands.github_host import github_host

    host = host or github_host()
    cid = client_id or "this Client ID"
    r = (get or requests.get)(f"{api_base(host)}/app", headers=_app_headers(jwt_token), timeout=15)
    if r.status_code == 200:
        return r.json() or {}
    if r.status_code == 404:
        raise AppCredentialsError(
            f"{host} has no GitHub App with Client ID {cid}. Check SCIENCEHANDS_GH_APP_CLIENT_ID: "
            f"an App registered on another GitHub instance (github.com, say) does not exist on {host}."
        )
    if r.status_code == 401:
        raise AppCredentialsError(
            f"{host} rejected the private key: it does not belong to the App with Client ID {cid}. "
            f"Use a key generated on that App's settings page on {host} (Developer settings -> "
            "GitHub Apps -> the App -> Private keys -> Generate a private key). "
            "See `sciencehands config show` for the key path in use."
        )
    raise GhAppAuthError(f"GET /app failed: {r.status_code} {r.text[:200]}")


def resolve_installation_id(jwt_token: str, repo: str) -> int:
    """Return the installation id for ``owner/repo`` (the App must be installed).

    Saves operators from hunting the id in the UI: the daemon already knows which
    repo it runs against.
    """
    if "/" not in repo:
        raise GhAppAuthError(f"expected owner/repo, got {repo!r}")
    owner, name = repo.split("/", 1)
    r = requests.get(
        f"{api_base()}/repos/{owner}/{name}/installation",
        headers=_app_headers(jwt_token),
        timeout=15,
    )
    if r.status_code == 404:
        raise GhAppAuthError(_not_installed_help(jwt_token, repo))
    if r.status_code != 200:
        raise GhAppAuthError(
            f"installation lookup for {repo} failed: {r.status_code} {r.text[:200]}"
        )
    inst_id = (r.json() or {}).get("id")
    if not inst_id:
        raise GhAppAuthError(f"installation lookup for {repo} returned no id")
    return int(inst_id)


def _not_installed_help(jwt_token: str, repo: str) -> str:
    """Say how to install the App on ``repo``, naming the App and its install page.

    The JWT was accepted (a bad one gets 401, not 404), so the App exists; it
    just has no installation that covers ``repo``. ``GET /app`` gives its slug
    and owner, best effort: without them the message stays generic.
    """
    from sciencehands.app.github_app_create import install_url
    from sciencehands.github_host import github_host

    host = github_host()
    try:
        r = requests.get(f"{api_base()}/app", headers=_app_headers(jwt_token), timeout=15)
        app = (r.json() or {}) if r.status_code == 200 else {}
    except (requests.RequestException, ValueError):
        app = {}
    slug = app.get("slug") or ""
    app_owner = (app.get("owner") or {}).get("login") or ""
    repo_owner = repo.split("/", 1)[0]

    name = f"GitHub App {slug!r}" if slug else "The GitHub App"
    lines = [f"{name} is not installed on {repo} (or its installation cannot see that repository)."]
    if slug:
        lines.append(
            f"Install it, choosing {repo_owner} as the account and adding {repo} "
            f"to the selected repositories: {install_url(host, slug)}"
        )
    else:
        lines.append(f"Install the App on {repo} from its settings page on {host}.")
    if app_owner and app_owner.lower() != repo_owner.lower():
        lines.append(
            f"The App belongs to {app_owner}. If it is private, only {app_owner} can "
            f"install it: make it public (App settings -> Advanced), or register your "
            f"own App with `sciencehands github-app create`."
        )
    lines.append(
        f"Then run `sciencehands github-app check --repo {repo}`. If this is the wrong "
        f"App or host, see `sciencehands config show` (SCIENCEHANDS_GH_APP_CLIENT_ID, "
        f"SCIENCEHANDS_GITHUB_HOST)."
    )
    return "\n  ".join(lines)


def mint_installation_token(jwt_token: str, installation_id: int) -> tuple[str, float]:
    """Exchange an app JWT for an installation access token.

    Returns ``(token, expires_at_epoch)``. This ``ghs_…`` token is the one that
    can act on repos — use it as GH_TOKEN.
    """
    r = requests.post(
        f"{api_base()}/app/installations/{installation_id}/access_tokens",
        headers=_app_headers(jwt_token),
        timeout=15,
    )
    if r.status_code != 201:
        error = InstallationNotFound if r.status_code == 404 else GhAppAuthError
        raise error(
            f"could not mint installation token (installation {installation_id}): "
            f"{r.status_code} {r.text[:200]}"
        )
    data = r.json() or {}
    token = data.get("token")
    if not token:
        raise GhAppAuthError("installation token response contained no token")
    return token, _parse_expiry(data.get("expires_at"))


@dataclass
class InstallationTokenManager:
    """Caches an installation token and re-mints it before it expires.

    Thread-safe: the daemon's poll loop and any background refresher can both
    call :meth:`current`. ``on_rotate`` (optional) fires with the new token each
    time one is minted — the daemon uses it to update ``os.environ`` and publish
    the token to running agent containers.
    """

    client_id: str
    private_key_pem: str
    repo: str = ""
    installation_id: Optional[int] = None
    refresh_margin_s: int = DEFAULT_REFRESH_MARGIN_S
    on_rotate: Optional[Callable[[str], None]] = None

    _token: Optional[str] = None
    _expires_at: float = 0.0
    _lock: threading.Lock = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        self._lock = threading.Lock()
        # Given up front (SCIENCEHANDS_GH_APP_INSTALLATION_ID), not looked up.
        self._pinned = self.installation_id is not None

    @property
    def expires_at(self) -> float:
        return self._expires_at

    def seconds_remaining(self) -> float:
        return max(0.0, self._expires_at - time.time())

    def current(self, *, force: bool = False) -> str:
        """Return a valid installation token, minting a new one if due."""
        with self._lock:
            if not force and self._token and self.seconds_remaining() > self.refresh_margin_s:
                return self._token
            return self._refresh_locked()

    def _refresh_locked(self) -> str:
        jwt_token = mint_jwt(self.client_id, self.private_key_pem)
        if self.installation_id is None:
            if not self.repo:
                raise GhAppAuthError(
                    "need SCIENCEHANDS_GH_APP_INSTALLATION_ID or a repo to resolve it"
                )
            self.installation_id = resolve_installation_id(jwt_token, self.repo)
        try:
            token, expires_at = mint_installation_token(jwt_token, self.installation_id)
        except InstallationNotFound:
            # A pinned id can be stale: left from another App in a different
            # settings file, say, after `sciencehands github-app create`. With a
            # repo to go by, use the installation this App really has there.
            if not (self._pinned and self.repo):
                raise
            stale = self.installation_id
            self.installation_id = resolve_installation_id(jwt_token, self.repo)
            self._pinned = False
            print(
                f"[gh-app] SCIENCEHANDS_GH_APP_INSTALLATION_ID={stale} is not an "
                f"installation of this App; using {self.installation_id}, its "
                f"installation on {self.repo}. Remove the stale setting."
            )
            token, expires_at = mint_installation_token(jwt_token, self.installation_id)
        self._token, self._expires_at = token, expires_at
        if self.on_rotate:
            try:
                self.on_rotate(token)
            except Exception as e:  # noqa: BLE001 - publishing must not break auth
                print(f"[gh-app] on_rotate callback failed: {e}")
        return token

    @classmethod
    def from_env(cls, repo: str = "", **kw) -> Optional["InstallationTokenManager"]:
        """Build from env, or return None when App auth isn't configured.

        Returning None (rather than raising) lets the daemon fall back to a PAT,
        so App auth can be adopted repo-by-repo.
        """
        client_id = (os.getenv("SCIENCEHANDS_GH_APP_CLIENT_ID") or "").strip()
        pem = _private_key_from_env()
        if not client_id or not pem:
            return None
        inst = (os.getenv("SCIENCEHANDS_GH_APP_INSTALLATION_ID") or "").strip()
        return cls(
            client_id=client_id,
            private_key_pem=pem,
            repo=repo,
            installation_id=int(inst) if inst.isdigit() else None,
            **kw,
        )


def write_token_file(path: Path, token: str) -> None:
    """Publish ``token`` to ``path`` (0600) for agent containers to read.

    Writes to a temp file in the SAME directory and renames. That is atomic (no
    torn reads mid-rotation) and, critically, the caller must bind-mount the
    *directory* into containers — not the file. A rename swaps the inode, and a
    file-level bind mount pins the old inode, so containers would keep reading a
    stale token forever.
    """
    _write_token_file(path, token, 0o600)


def _write_token_file(path: Path, token: str, mode: int) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(token)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def publish_agent_token(auth_dir: Path, token: str) -> None:
    """Publish private host and container-readable copies for atomic rotation.

    Only the inner directory is mounted. Its readable file remains inaccessible
    to other host users because the outer auth directory is owner-only.
    """
    auth_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    auth_dir.chmod(0o700)
    container_dir = auth_dir / "container"
    container_dir.mkdir(mode=0o755, exist_ok=True)
    container_dir.chmod(0o755)
    write_token_file(auth_dir / "gh_token", token)
    _write_token_file(container_dir / "gh_token", token, 0o644)


# ---- helpers --------------------------------------------------------------
def _app_headers(jwt_token: str) -> dict:
    return {
        "Authorization": f"Bearer {jwt_token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "sciencehands-daemon",
    }


def _private_key_from_env() -> str:
    """Read PEM contents from SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH."""
    key_path = (os.getenv("SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH") or "").strip()
    if not key_path:
        return ""
    p = Path(key_path).expanduser()
    if not p.is_file():
        raise GhAppAuthError(f"SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH not found: {p}")
    return p.read_text()


def _parse_expiry(expires_at: Optional[str]) -> float:
    """GitHub returns ISO-8601 UTC (e.g. 2026-08-27T12:00:00Z). Fall back to
    50 minutes out if it is missing/unparseable, so we still rotate."""
    if expires_at:
        try:
            return datetime.fromisoformat(expires_at.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    return time.time() + 3000
