"""Join a team's existing GitHub App (``sciencehands github-app share`` / ``join``).

A team member who runs ScienceHands as the team's App needs two things from
someone who already does: the App's settings, which are not secret, and a
private key of their own. GitHub has no API for generating a key, so that one
step stays on the App's settings page. These commands handle the rest:

- ``share``, run by anyone already set up, prints the settings as a block to
  send or paste: host, Client ID, slug, and the runner label when it is not the
  default. Never the key or its path.
- ``join``, run by the new member, takes that block and their key file. It
  accepts only those settings from the block, checks the key really belongs to
  the App (``GET /app`` as the App), copies the key next to the settings file
  with mode 600, and writes the settings, the same file ``sciencehands init``
  writes.
"""

from __future__ import annotations

import os
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Optional

import requests

from sciencehands import github_host as ghhost
from sciencehands import settings as st
from sciencehands.app import gh_app_auth

#: The only settings a shared block may carry. Anything else in it (a key path,
#: a token, an LLM endpoint) is ignored: a file someone sent must not be able to
#: redirect your settings.
SHARED_KEYS = (
    ghhost.HOST_ENV,
    "SCIENCEHANDS_GH_APP_CLIENT_ID",
    "SCIENCEHANDS_APP_SLUG",
    "SCIENCEHANDS_TEAM_RENDER_APP_ID",
    "SCIENCEHANDS_TEAM_RUNS_ON",
)
_DEFAULT_RUNS_ON = "ubuntu-latest"


class JoinError(RuntimeError):
    pass


def share_block(environ: Optional[Dict[str, str]] = None) -> str:
    """The App settings to hand a team member, from the resolved settings."""
    env = os.environ if environ is None else environ
    client_id = (env.get("SCIENCEHANDS_GH_APP_CLIENT_ID") or "").strip()
    if not client_id:
        raise JoinError(
            "no GitHub App in your settings, so there is nothing to share. Set one up with "
            "`sciencehands github-app create` or `join` first."
        )
    host = ghhost.normalize_host(env.get(ghhost.HOST_ENV) or env.get("GH_HOST"))
    values = {
        ghhost.HOST_ENV: host,
        "SCIENCEHANDS_GH_APP_CLIENT_ID": client_id,
        "SCIENCEHANDS_APP_SLUG": (env.get("SCIENCEHANDS_APP_SLUG") or "").strip(),
        "SCIENCEHANDS_TEAM_RUNS_ON": (env.get("SCIENCEHANDS_TEAM_RUNS_ON") or "").strip(),
    }
    render_app = (env.get("SCIENCEHANDS_TEAM_RENDER_APP_ID") or "").strip()
    if render_app:
        values["SCIENCEHANDS_TEAM_RENDER_APP_ID"] = render_app
    if values["SCIENCEHANDS_TEAM_RUNS_ON"] in ("", _DEFAULT_RUNS_ON):
        del values["SCIENCEHANDS_TEAM_RUNS_ON"]
    if not values["SCIENCEHANDS_APP_SLUG"]:
        del values["SCIENCEHANDS_APP_SLUG"]
    lines = [
        f"# ScienceHands GitHub App settings for {host}. Not secret: no key, no token.",
        "# Join with: sciencehands github-app join THIS_FILE --key YOUR_KEY.pem",
    ]
    lines += [f"{k}='{v}'" for k, v in values.items()]
    return "\n".join(lines) + "\n"


def share_hint(environ: Optional[Dict[str, str]] = None, get: Callable = requests.get) -> str:
    """What to send along with the block: a private key made for that person."""
    env = os.environ if environ is None else environ
    host = ghhost.normalize_host(env.get(ghhost.HOST_ENV) or env.get("GH_HOST"))
    where = "the App's settings page (Private keys)"
    try:
        from sciencehands.app.github_app_check import settings_url

        pem = gh_app_auth._private_key_from_env()
        jwt = gh_app_auth.mint_jwt(env["SCIENCEHANDS_GH_APP_CLIENT_ID"], pem)
        r = get(f"{ghhost.api_base(host)}/app", headers=gh_app_auth._app_headers(jwt), timeout=15)
        if r.status_code == 200:
            # The key section is on the App's General page, one level up from permissions.
            where = settings_url(host, r.json() or {}).rsplit("/permissions", 1)[0]
    except Exception:  # noqa: BLE001 - only a nicer hint; the block is what matters
        pass
    return (
        "\nSend this along with a private key made for that person: generate one at\n"
        f"  {where}\n"
        "  (Private keys -> Generate a private key). One key per person, so any one can be\n"
        "  deleted later without affecting the others. Send the key securely, never in a\n"
        "  public channel; anyone holding it can act as the App."
    )


def _read_block(source: str) -> Dict[str, str]:
    """Settings from a file, or from stdin when ``source`` is ``-``."""
    if source == "-":
        text = sys.stdin.read()
        with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False) as f:
            f.write(text)
        try:
            return st.read_env_file(Path(f.name))
        finally:
            os.unlink(f.name)
    path = Path(source).expanduser()
    if not path.is_file():
        raise JoinError(f"no such file: {path}")
    return st.read_env_file(path)


def _looks_like_a_private_key(text: str) -> bool:
    return "-----BEGIN" in text and "PRIVATE KEY-----" in text


@dataclass
class Joined:
    slug: str
    host: str
    key_path: Path
    settings_file: Path
    ignored: list


def verify_key(client_id: str, pem: str, host: str, get: Callable = requests.get) -> dict:
    """Sign in as the App with this key; returns the App, or raises JoinError."""
    try:
        jwt = gh_app_auth.mint_jwt(client_id, pem)
    except Exception as e:  # noqa: BLE001 - a malformed key raises from the crypto stack
        raise JoinError(f"the key could not be used: {e}") from e
    try:
        return gh_app_auth.verify_app(jwt, client_id, get=get, host=host)
    except gh_app_auth.GhAppAuthError as e:
        raise JoinError(str(e)) from e


def run_join(
    source: str,
    key: Path,
    *,
    settings_file: Optional[Path] = None,
    check: bool = True,
    get: Callable = requests.get,
    say: Callable[[str], None] = print,
) -> Joined:
    shared = _read_block(source)
    ignored = sorted(k for k in shared if k not in SHARED_KEYS)
    values = {k: shared[k] for k in SHARED_KEYS if shared.get(k)}
    client_id = values.get("SCIENCEHANDS_GH_APP_CLIENT_ID")
    if not client_id:
        raise JoinError("the shared settings have no SCIENCEHANDS_GH_APP_CLIENT_ID")
    host = ghhost.normalize_host(values.get(ghhost.HOST_ENV))

    key = key.expanduser()
    if not key.is_file():
        raise JoinError(f"no such key file: {key}")
    pem = key.read_text(encoding="utf-8")
    if not _looks_like_a_private_key(pem):
        raise JoinError(f"{key} is not a private key (.pem) file")

    slug = values.get("SCIENCEHANDS_APP_SLUG", "")
    if check:
        app = verify_key(client_id, pem, host, get=get)
        slug = slug or app.get("slug", "")
    if not slug:
        raise JoinError(
            "the shared settings have no SCIENCEHANDS_APP_SLUG, and without checking the key "
            "it cannot be looked up; ask for the slug"
        )

    settings_file = (settings_file or st.user_env_file()).expanduser().resolve()
    settings_file.parent.mkdir(parents=True, exist_ok=True)
    dest = settings_file.parent / key.name
    if dest.resolve() != key.resolve():
        if dest.exists():
            if dest.read_text(encoding="utf-8") != pem:
                raise JoinError(f"{dest} already exists with a different key; not overwriting it")
        else:
            # Born 600 and exclusive, like a key from `github-app create`.
            fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(pem)
    else:
        dest.chmod(0o600)

    updates: Dict[str, Optional[str]] = {
        ghhost.HOST_ENV: host,
        "SCIENCEHANDS_GH_APP_CLIENT_ID": client_id,
        "SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH": str(dest),
        "SCIENCEHANDS_APP_SLUG": slug,
        # Looked up from the repo; an id from some other App would win otherwise.
        "SCIENCEHANDS_GH_APP_INSTALLATION_ID": None,
    }
    for name in ("SCIENCEHANDS_TEAM_RUNS_ON", "SCIENCEHANDS_TEAM_RENDER_APP_ID"):
        if values.get(name):
            updates[name] = values[name]
    st.update_env_file(settings_file, updates)

    say(f"Joined the GitHub App '{slug}' on {host}.")
    if check:
        say("  key           checked: GitHub accepts it for this App")
    say(f"  private key   {st.display_path(dest)} (mode 600)")
    say(f"  settings      {st.display_path(settings_file)}")
    if ignored:
        say(f"  ignored from the shared settings (not App settings): {', '.join(ignored)}")
    if source != "-" and Path(source).expanduser().resolve() != settings_file:
        say("Imported the App settings. Your original team env file is unchanged.")
    if dest.resolve() != key.resolve():
        say(f"ScienceHands uses its own copy of the private key. Your original at {key} is unchanged.")
    else:
        say("The private key was already in place; no copy was made.")
    say("Next: check the App can reach your repository:")
    say("  sciencehands github-app check --repo OWNER/REPO")
    return Joined(slug=slug, host=host, key_path=dest, settings_file=settings_file, ignored=ignored)
