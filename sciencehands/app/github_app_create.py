"""Register your own ScienceHands GitHub App in one click (``sciencehands github-app create``).

Uses GitHub's App manifest flow:

1. A local page posts ``github_app_manifest.json`` (name, permissions, no webhook)
   to ``https://<host>/settings/apps/new``, or the organization's equivalent.
2. You review it and click **Create GitHub App**. GitHub redirects back to this
   process on ``127.0.0.1`` with a one-time ``code``.
3. ``POST /app-manifests/{code}/conversions`` turns the code into the App's Client
   ID, slug and private key. The key is saved next to your settings file (mode
   600) and the three values are written into it, the same file ``sciencehands
   init`` writes.

Nothing listens on a public address, and the code is accepted only with the random
``state`` this process generated. Works on GitHub Enterprise Server too: every URL
follows ``SCIENCEHANDS_GITHUB_HOST``.
"""

from __future__ import annotations

import html
import json
import os
import re
import secrets
import subprocess
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Optional, Sequence
from urllib.parse import parse_qs, urlparse

import requests

from sciencehands import github_host as ghhost
from sciencehands import settings as st

MANIFEST_PATH = Path(__file__).with_name("github_app_manifest.json")

#: How long to wait for you to finish on GitHub before giving up.
DEFAULT_TIMEOUT_S = 900


#: GitHub refuses a longer App name.
MAX_NAME_LEN = 34


class AppCreateError(RuntimeError):
    pass


def app_slug(name: str) -> str:
    """The slug GitHub derives from an App name: lowercase words joined by ``-``."""
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def app_page_url(host: str, slug: str) -> str:
    """The App's public page."""
    return install_url(host, slug).removesuffix("/installations/new")


def name_taken(name: str, host: str, get: Callable = requests.get) -> bool:
    """Whether a public App on ``host`` already has ``name``'s slug.

    App names are unique across a whole GitHub instance, not per account. A
    private App is invisible here (404), so False is no guarantee.
    """
    try:
        r = get(f"{ghhost.api_base(host)}/apps/{app_slug(name)}", timeout=10)
    except requests.RequestException:
        return False
    return r.status_code == 200


def choose_name(
    name: Optional[str],
    defaults: Sequence[str],
    owner: Optional[str],
    host: str,
    get: Callable = requests.get,
) -> str:
    """The App name to create: ``name`` if given, else the first free default.

    ``defaults[0]`` is tried bare, then each default followed by ``owner``
    (within GitHub's 34-character limit), so a name another account already
    took falls back to one of your own.
    """
    unique = f"App names are unique across all of {host}, not per account"
    if name:
        if name_taken(name, host, get):
            raise AppCreateError(
                f"{host} already has an App named {name!r} "
                f"({app_page_url(host, app_slug(name))}). {unique}: choose another --name."
            )
        return name
    candidates = [defaults[0]]
    if owner:
        candidates += [f"{d} {owner}" for d in defaults if len(f"{d} {owner}") <= MAX_NAME_LEN]
    for candidate in candidates:
        if not name_taken(candidate, host, get):
            return candidate
    raise AppCreateError(
        f"{host} already has Apps named {', '.join(repr(c) for c in candidates)}. "
        f"{unique}: choose one with --name."
    )


def name_hint(host: str) -> str:
    """What to do when GitHub still says the name is taken (a private App there)."""
    return (
        f"  App names are unique across all of {host}. If GitHub says the name is "
        "taken, change it on that page, or rerun with --name."
    )


def gh_login(host: str, run: Callable = subprocess.run) -> Optional[str]:
    """The account `gh` is logged in as on ``host``, or None."""
    env = {
        k: v for k, v in os.environ.items()
        if k not in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
    }
    env.update(ghhost.gh_cli_env(host=host))
    try:
        r = run(["gh", "api", "user", "--jq", ".login"], env=env, capture_output=True, text=True)
    except OSError:  # gh is not installed
        return None
    if r.returncode != 0:
        return None
    return (r.stdout or "").strip() or None


def load_manifest(name: str, redirect_url: str, path: Path = MANIFEST_PATH) -> dict:
    """A shipped manifest with this App's name and the local redirect filled in."""
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["name"] = name
    manifest["redirect_url"] = redirect_url
    return manifest


def new_app_url(host: str, org: Optional[str] = None) -> str:
    """Where the manifest is posted: your account's or an organization's new-App page."""
    base = ghhost.web_url(host)
    if org:
        return f"{base}/organizations/{org}/settings/apps/new"
    return f"{base}/settings/apps/new"


def install_url(host: str, slug: str) -> str:
    """The page that installs the App on repositories."""
    if ghhost.is_dotcom(host):
        return f"https://github.com/apps/{slug}/installations/new"
    return f"{ghhost.web_url(host)}/github-apps/{slug}/installations/new"


def convert_code(code: str, host: str, post: Callable = requests.post) -> dict:
    """Exchange the one-time manifest code for the new App's credentials (no auth)."""
    r = post(
        f"{ghhost.api_base(host)}/app-manifests/{code}/conversions",
        headers={"Accept": "application/vnd.github+json"},
        timeout=30,
    )
    if r.status_code != 201:
        raise AppCreateError(
            f"GitHub refused the App manifest code (HTTP {r.status_code}): {r.text[:300]}. "
            "Codes expire after an hour and work once; run the command again."
        )
    return r.json()


@dataclass
class CreatedApp:
    slug: str
    client_id: str
    key_path: Path
    html_url: str
    install_url: str


def save_credentials(conv: dict, host: str, settings_file: Path) -> CreatedApp:
    """Write the private key (mode 600) and the App settings into ``settings_file``."""
    slug, client_id, pem = conv.get("slug"), conv.get("client_id"), conv.get("pem")
    if not (slug and client_id and pem):
        raise AppCreateError(f"GitHub's reply is missing slug, client_id or pem: {sorted(conv)}")
    # Absolute, so the saved key path works from any directory (a relative
    # --env-file would otherwise save a path relative to where this ran).
    settings_file = settings_file.expanduser().resolve()
    settings_file.parent.mkdir(parents=True, exist_ok=True)
    key_path = settings_file.parent / f"{slug}.private-key.pem"
    # Created exclusively and with mode 600 in one step, so it is never readable
    # by others, not even for the moment before a chmod, and never overwritten.
    try:
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise AppCreateError(f"{key_path} already exists; not overwriting a private key.")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(pem)
    updates = {
        "SCIENCEHANDS_GH_APP_CLIENT_ID": client_id,
        "SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH": str(key_path),
        "SCIENCEHANDS_APP_SLUG": slug,
        # Resolved from the repo at startup. A stale id left in another settings
        # file still applies, so the token manager falls back to the repo's
        # installation when a pinned id does not belong to this App.
        "SCIENCEHANDS_GH_APP_INSTALLATION_ID": None,
        # Always, github.com included: the App exists only on this instance, and
        # another settings file naming a different host must not pair with it.
        ghhost.HOST_ENV: host,
    }
    st.update_env_file(settings_file, updates)
    return CreatedApp(
        slug=slug,
        client_id=client_id,
        key_path=key_path,
        html_url=conv.get("html_url") or "",
        install_url=install_url(host, slug),
    )


def _start_page(action: str, manifest: dict, state: str) -> bytes:
    """An auto-submitting form: GitHub's manifest flow only accepts a POST."""
    return f"""<!doctype html>
<html><head><meta charset="utf-8"><title>Create the ScienceHands GitHub App</title></head>
<body style="font-family:system-ui,sans-serif;max-width:40em;margin:3em auto">
<p>Sending you to GitHub to create <b>{html.escape(manifest["name"])}</b>…</p>
<form id="f" method="post" action="{html.escape(action)}?state={html.escape(state)}">
<input type="hidden" name="manifest" value="{html.escape(json.dumps(manifest))}">
<button type="submit">Continue to GitHub</button>
</form>
<script>document.getElementById("f").submit()</script>
</body></html>""".encode()


_DONE_PAGE = b"""<!doctype html><html><head><meta charset="utf-8"><title>Done</title></head>
<body style="font-family:system-ui,sans-serif;max-width:40em;margin:3em auto">
<p>The App was created. Return to the terminal to finish.</p></body></html>"""


def wait_for_code(
    action: str,
    name: str,
    open_browser: Callable[[str], object],
    say: Callable[[str], None],
    timeout_s: float = DEFAULT_TIMEOUT_S,
    manifest_path: Path = MANIFEST_PATH,
) -> str:
    """Serve the start page on 127.0.0.1, open it, and return the code GitHub sends back."""
    state = secrets.token_urlsafe(24)
    result: dict = {}
    done = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        # A spare connection the browser never uses is dropped after this long,
        # instead of holding a thread forever.
        timeout = 10

        def log_message(self, *args):  # keep the terminal quiet
            pass

        def _send(self, status: int, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            url = urlparse(self.path)
            if url.path == "/":
                manifest = load_manifest(name, f"{base}/callback", manifest_path)
                self._send(200, _start_page(action, manifest, state))
                return
            if url.path == "/callback":
                q = parse_qs(url.query)
                if q.get("state", [""])[0] != state or not q.get("code"):
                    self._send(400, b"Unexpected request; start again from the terminal.")
                    return
                result["code"] = q["code"][0]
                self._send(200, _DONE_PAGE)
                done.set()
                return
            self._send(404, b"Not found")

    # Threaded, with daemon request threads: a browser often opens a spare
    # connection it never uses, which would stall a single-threaded server (and
    # its shutdown) while the real request waits.
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    # And don't wait for them on close: ThreadingMixIn joins every request
    # thread in server_close() by default, so that same idle connection would
    # hang the command after GitHub's reply (or after the timeout).
    server.block_on_close = False
    base = f"http://127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        say(f"Opening {base}/ in your browser. If it does not open, visit it yourself.")
        open_browser(f"{base}/")
        if not done.wait(timeout_s):
            raise AppCreateError(
                f"No reply from GitHub after {int(timeout_s)}s. Run the command again "
                "when you are ready to create the App."
            )
    finally:
        server.shutdown()
        server.server_close()
    return result["code"]


DEFAULT_NAME = "ScienceHands"


def run_create(
    *,
    name: Optional[str],
    org: Optional[str],
    host: Optional[str] = None,
    settings_file: Optional[Path] = None,
    open_browser: Optional[Callable[[str], object]] = None,
    say: Callable[[str], None] = print,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    get: Callable = requests.get,
    run: Callable = subprocess.run,
) -> CreatedApp:
    import webbrowser

    host = ghhost.normalize_host(host) if host else ghhost.github_host()
    settings_file = settings_file or st.user_env_file()
    action = new_app_url(host, org)
    owner = f"organization {org}" if org else "your personal account"
    login = org or (None if name else gh_login(host, run))
    name = choose_name(name, (DEFAULT_NAME,), login, host, get)
    say(f"Creating GitHub App '{name}' under {owner} on {host}.")
    say(name_hint(host))
    code = wait_for_code(action, name, open_browser or webbrowser.open, say, timeout_s)
    app = save_credentials(convert_code(code, host), host, settings_file)
    say(f"Created {app.html_url or app.slug}.")
    say(f"  private key   {st.display_path(app.key_path)} (mode 600)")
    say(f"  settings      {st.display_path(settings_file)}: Client ID, key path and slug")
    say("Next: install the App on the repositories ScienceHands should work on:")
    say(f"  {app.install_url}")
    say("then check access with `sciencehands init --repo OWNER/REPO`.")
    return app
