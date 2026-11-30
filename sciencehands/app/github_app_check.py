"""Compare a GitHub App's permissions with what ScienceHands needs (``sciencehands github-app check``).

The needed set is ``github_app_manifest.json``, the same file ``github-app create``
registers Apps from. The check reads, never writes:

- ``GET /app`` (as the App, with a short-lived JWT): the permissions and webhook
  events the App is registered with.
- with ``--repo``, ``GET /repos/{repo}/installation``: the permissions that
  repository's installation has **accepted**. An installation keeps its old
  grant until an owner accepts a change, so the two can differ.

Missing permissions are errors (some ScienceHands operation will fail); extra
ones are reported as removable, which is the least-privilege pass. GitHub has no
API for changing an App's permissions, so removing them is done by an owner in
the App's settings; the report links the page.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

import requests

from sciencehands import github_host as ghhost
from sciencehands.app import gh_app_auth
from sciencehands.app.github_app_create import MANIFEST_PATH

_LEVELS = {"read": 1, "write": 2, "admin": 3}


def needed_permissions() -> Dict[str, str]:
    return dict(json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))["default_permissions"])


@dataclass
class Comparison:
    missing: Dict[str, str] = field(default_factory=dict)  # name -> needed level
    weaker: Dict[str, tuple] = field(default_factory=dict)  # name -> (have, need)
    extra: Dict[str, str] = field(default_factory=dict)  # name -> level held, not needed
    stronger: Dict[str, tuple] = field(default_factory=dict)  # name -> (have, need)

    @property
    def ok(self) -> bool:
        return not (self.missing or self.weaker)

    @property
    def minimal(self) -> bool:
        return self.ok and not (self.extra or self.stronger)


def compare(have: Dict[str, str], need: Dict[str, str]) -> Comparison:
    c = Comparison()
    for name, level in need.items():
        got = have.get(name)
        if got is None:
            c.missing[name] = level
        elif _LEVELS.get(got, 0) < _LEVELS.get(level, 0):
            c.weaker[name] = (got, level)
        elif _LEVELS.get(got, 0) > _LEVELS.get(level, 0):
            c.stronger[name] = (got, level)
    for name, level in have.items():
        if name not in need:
            c.extra[name] = level
    return c


def settings_url(host: str, app: dict) -> str:
    """The App's "Permissions & events" settings page."""
    slug = app.get("slug", "")
    owner = app.get("owner") or {}
    base = ghhost.web_url(host)
    if owner.get("type") == "Organization":
        return f"{base}/organizations/{owner.get('login')}/settings/apps/{slug}/permissions"
    return f"{base}/settings/apps/{slug}/permissions"


def _get(url: str, jwt: str, get: Callable) -> dict:
    r = get(url, headers=gh_app_auth._app_headers(jwt), timeout=30)
    if r.status_code == 404 and "/installation" in url:
        raise gh_app_auth.GhAppAuthError(
            "the App is not installed on that repository (or cannot see it)"
        )
    if r.status_code != 200:
        raise gh_app_auth.GhAppAuthError(f"GET {url} failed: HTTP {r.status_code} {r.text[:200]}")
    return r.json() or {}


def _lines(c: Comparison) -> List[str]:
    out = []
    for name, level in sorted(c.missing.items()):
        out.append(f"  MISSING   {name}: {level}")
    for name, (have, need) in sorted(c.weaker.items()):
        out.append(f"  TOO LOW   {name}: {have}, needs {need}")
    for name, (have, need) in sorted(c.stronger.items()):
        out.append(f"  LOWER TO  {name}: {need} (has {have})")
    for name, level in sorted(c.extra.items()):
        out.append(f"  REMOVE    {name}: {level}")
    return out


def run_check(
    *,
    repo: Optional[str] = None,
    client_id: Optional[str] = None,
    private_key_pem: Optional[str] = None,
    host: Optional[str] = None,
    get: Callable = requests.get,
    say: Callable[[str], None] = print,
) -> int:
    """Print the comparison; exit status 1 when a needed permission is missing."""
    import os

    host = ghhost.normalize_host(host) if host else ghhost.github_host()
    client_id = client_id or (os.getenv("SCIENCEHANDS_GH_APP_CLIENT_ID") or "").strip()
    private_key_pem = private_key_pem or gh_app_auth._private_key_from_env()
    if not (client_id and private_key_pem):
        raise gh_app_auth.GhAppAuthError(
            "no GitHub App configured: set SCIENCEHANDS_GH_APP_CLIENT_ID and "
            "SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH (or run `sciencehands github-app create`)"
        )
    jwt = gh_app_auth.mint_jwt(client_id, private_key_pem)
    api = ghhost.api_base(host)
    need = needed_permissions()

    app = gh_app_auth.verify_app(jwt, client_id, get=get, host=host)
    registered = compare(app.get("permissions") or {}, need)
    say(f"App {app.get('slug')} on {host}, owned by {(app.get('owner') or {}).get('login')}")
    if registered.minimal:
        say("  Permissions: exactly what ScienceHands needs.")
    else:
        say("  Permissions compared with what ScienceHands needs:")
        for line in _lines(registered):
            say(line)
    events = app.get("events") or []
    if events:
        say(f"  WEBHOOK EVENTS subscribed but unused (ScienceHands polls): {', '.join(sorted(events))}")
    if not registered.minimal or events:
        say(f"  Change them at {settings_url(host, app)}")

    status = 0 if registered.ok else 1
    if repo:
        inst = _get(f"{api}/repos/{repo}/installation", jwt, get)
        accepted = compare(inst.get("permissions") or {}, need)
        say(f"Installation on {repo} (id {inst.get('id')}):")
        if accepted.ok:
            say("  Has accepted every permission ScienceHands needs.")
        else:
            say("  Lacks permissions ScienceHands needs. If the App already has them, an")
            say("  owner must accept the change on the installation's settings page:")
            for line in _lines(accepted):
                if not line.lstrip().startswith(("REMOVE", "LOWER")):
                    say(line)
            status = 1
    return status
