"""Create and wire up the Team Renderer App (``sciencehands github-app create --renderer``).

The renderer is a second, small GitHub App that the team-roster workflow
(``render_team.yaml``) uses to commit generated files to a protected default
branch. GitHub has no API for creating or installing an App, so two clicks stay
manual. This does everything around them:

1. Opens the prefilled App page (the same manifest flow as ``github-app create``,
   with only Contents and Discussions read/write). You click **Create**.
2. Saves the private key next to your settings file (mode 600) and records
   ``SCIENCEHANDS_TEAM_RENDER_APP_ID`` there.
3. Opens the install page and waits until the App is installed. You click
   **Install**.
4. Stores ``TEAM_RENDER_APP_ID`` and ``TEAM_RENDER_APP_PRIVATE_KEY`` as Actions
   secrets with your ``gh`` login: once at organization level, shared with the
   repos the App is installed on, or on each repo for a personal account.
5. Adds the App to the bypass list of each repo's PR-requiring rulesets.

Steps 4 and 5 need admin rights; when they fail, the commands to run by hand
are printed instead.
"""

from __future__ import annotations

import os
import subprocess
import time
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional, Sequence

import requests

from sciencehands import github_host as ghhost
from sciencehands import settings as st
from sciencehands.app import github_app_create as gac
from sciencehands.app import gh_app_auth
from sciencehands.app.team_protection import ensure_team_render_bypass

MANIFEST_PATH = Path(__file__).with_name("team_render_app_manifest.json")
DEFAULT_NAME = "ScienceHands Team Renderer"
#: Shorter, to fit an owner after it within GitHub's 34-character limit.
SHORT_NAME = "ScienceHands Renderer"
APP_ID_SETTING = "SCIENCEHANDS_TEAM_RENDER_APP_ID"
SECRET_ID = "TEAM_RENDER_APP_ID"
SECRET_KEY = "TEAM_RENDER_APP_PRIVATE_KEY"

#: How long to wait for the install click, and how often to look.
INSTALL_TIMEOUT_S = 900
INSTALL_POLL_S = 3


@dataclass
class Installation:
    account: str
    selection: str  # "all" or "selected"
    repos: List[str] = field(default_factory=list)  # owner/name


@dataclass
class RendererApp:
    app_id: int
    slug: str
    client_id: str
    key_path: Path
    install_url: str


def save_renderer(conv: dict, host: str, settings_file: Path) -> RendererApp:
    """Write the private key (mode 600, never overwritten) and record the App id."""
    app_id, slug, client_id, pem = (conv.get(k) for k in ("id", "slug", "client_id", "pem"))
    if not (app_id and slug and client_id and pem):
        raise gac.AppCreateError(
            f"GitHub's reply is missing id, slug, client_id or pem: {sorted(conv)}"
        )
    settings_file = settings_file.expanduser().resolve()
    settings_file.parent.mkdir(parents=True, exist_ok=True)
    # The App id keeps a recreated App (same slug) from colliding with an old key,
    # which would otherwise stop the run after GitHub has handed over the only copy.
    key_path = settings_file.parent / f"{slug}-{app_id}.private-key.pem"
    try:
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise gac.AppCreateError(f"{key_path} already exists; not overwriting a private key.")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(pem)
    st.update_env_file(settings_file, {APP_ID_SETTING: str(app_id)})
    return RendererApp(int(app_id), slug, client_id, key_path, gac.install_url(host, slug))


def wait_for_installation(
    app: RendererApp,
    pem: str,
    host: str,
    *,
    owner: Optional[str] = None,
    get: Callable = requests.get,
    post: Callable = requests.post,
    sleep: Callable[[float], None] = time.sleep,
    timeout_s: float = INSTALL_TIMEOUT_S,
) -> Installation:
    """Poll until the App has an installation (on ``owner`` when given) and list its repos."""
    api = ghhost.api_base(host)
    deadline = time.monotonic() + timeout_s
    while True:
        headers = gh_app_auth._app_headers(gh_app_auth.mint_jwt(app.client_id, pem))
        r = get(f"{api}/app/installations", headers=headers, timeout=15)
        if r.status_code != 200:
            raise gac.AppCreateError(
                f"could not list the App's installations: {r.status_code} {r.text[:200]}"
            )
        found = [
            i for i in (r.json() or [])
            if not owner or (i.get("account") or {}).get("login", "").lower() == owner.lower()
        ]
        if found:
            inst = found[0]
            break
        if time.monotonic() >= deadline:
            raise gac.AppCreateError(
                f"The App was not installed within {int(timeout_s)}s. Install it at "
                f"{app.install_url}, then set its secrets as shown under "
                "\"Creating the renderer App\" in docs/sciencehands/app.md."
            )
        sleep(INSTALL_POLL_S)

    t = post(
        f"{api}/app/installations/{inst['id']}/access_tokens", headers=headers, timeout=15
    )
    if t.status_code != 201:
        raise gac.AppCreateError(
            f"could not get an installation token: {t.status_code} {t.text[:200]}"
        )
    token_headers = {**headers, "Authorization": f"Bearer {t.json()['token']}"}
    repos: List[str] = []
    page = 1
    while True:
        rr = get(
            f"{api}/installation/repositories",
            headers=token_headers,
            params={"per_page": 100, "page": page},
            timeout=15,
        )
        if rr.status_code != 200:
            raise gac.AppCreateError(
                f"could not list the installation's repositories: {rr.status_code}"
            )
        batch = [x["full_name"] for x in (rr.json() or {}).get("repositories", [])]
        repos += batch
        if len(batch) < 100:
            break
        page += 1
    return Installation(
        account=(inst.get("account") or {}).get("login", ""),
        selection=inst.get("repository_selection", "selected"),
        repos=repos,
    )


def _gh(args: Sequence[str], host: str, run: Callable, stdin: Optional[str] = None):
    env = {
        k: v for k, v in os.environ.items()
        if k not in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
    }
    env.update(ghhost.gh_cli_env(host=host))
    return run(["gh", *args], input=stdin, env=env, capture_output=True, text=True)


def set_secrets(
    app: RendererApp,
    pem: str,
    host: str,
    *,
    org: Optional[str],
    repos: Sequence[str],
    selection: str,
    say: Callable[[str], None],
    run: Callable = subprocess.run,
) -> bool:
    """Store the App id and key as Actions secrets with the user's ``gh`` login."""
    if org:
        if selection == "all":
            scope = ["--org", org, "--visibility", "all"]
            where = f"organization {org} (all repositories)"
        else:
            names = ",".join(r.split("/", 1)[1] for r in repos)
            scope = ["--org", org, "--visibility", "selected", "--repos", names]
            where = f"organization {org} (shared with {len(repos)} repositories)"
        targets = [(scope, where)]
    else:
        targets = [(["--repo", r], r) for r in repos]

    ok = True
    for scope, where in targets:
        a = _gh(["secret", "set", SECRET_ID, *scope, "--body", str(app.app_id)], host, run)
        b = _gh(["secret", "set", SECRET_KEY, *scope], host, run, stdin=pem) if a.returncode == 0 else a
        if a.returncode == 0 and b.returncode == 0:
            say(f"  [+] secrets set on {where}")
            continue
        ok = False
        err = (b.stderr or b.stdout or "").strip().splitlines()[-1:] or ["gh failed"]
        say(f"  [!] could not set secrets on {where}: {err[0]}")
        say("      Needs admin there and `gh auth login" + ("" if ghhost.is_dotcom(host) else f" --hostname {host}") + "`. By hand:")
        say(f"        GH_HOST={host} gh secret set {SECRET_ID} {' '.join(scope)} --body {app.app_id}")
        say(f"        GH_HOST={host} gh secret set {SECRET_KEY} {' '.join(scope)} < {app.key_path}")
    return ok


def _gh_token(host: str, run: Callable) -> str:
    provision = os.environ.get("SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN", "").strip()
    if provision:
        return provision
    env = {
        k: v for k, v in os.environ.items()
        if k not in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
    }
    r = run(["gh", "auth", "token", "--hostname", host], env=env, capture_output=True, text=True)
    return (r.stdout or "").strip() if r.returncode == 0 else ""


def resolve_owner(
    org: Optional[str], repos: Sequence[str], host: str, run: Callable = subprocess.run
) -> tuple[Optional[str], Optional[str]]:
    """``(org, account)``: the organization to own the App (None for a personal
    account) and the account it must be installed on (None: any).

    A private App can only be installed on the account that owns it, so the App
    must belong to whoever owns the ``repos``.
    """
    bad = [r for r in repos if r.count("/") != 1 or not all(r.split("/"))]
    if bad:
        raise gac.AppCreateError(f"expected OWNER/REPO, got {', '.join(bad)}")
    owners = {r.split("/", 1)[0].lower(): r.split("/", 1)[0] for r in repos}
    if len(owners) > 1:
        raise gac.AppCreateError(
            f"the repositories have different owners ({', '.join(owners.values())}); "
            "run the command once per owner"
        )
    owner = next(iter(owners.values()), None)
    if org:
        if owner and owner.lower() != org.lower():
            raise gac.AppCreateError(
                f"--org {org} does not own {repos[0]}: a private App can only be installed "
                "on the account that owns it"
            )
        return org, org
    if not owner:
        return None, None
    r = _gh(["api", f"users/{owner}", "--jq", ".type"], host, run)
    if r.returncode != 0:
        raise gac.AppCreateError(
            f"could not look up {owner} on {host}: {(r.stderr or r.stdout).strip()[:200]}. "
            f"Is `gh` logged in there (`gh auth login --hostname {host}`)?"
        )
    return (owner, owner) if r.stdout.strip() == "Organization" else (None, owner)


def run_create_renderer(
    *,
    name: Optional[str] = None,
    org: Optional[str] = None,
    repos: Sequence[str] = (),
    host: Optional[str] = None,
    settings_file: Optional[Path] = None,
    open_browser: Optional[Callable[[str], object]] = None,
    say: Callable[[str], None] = print,
    run: Callable = subprocess.run,
    timeout_s: float = gac.DEFAULT_TIMEOUT_S,
    get: Callable = requests.get,
) -> RendererApp:
    host = ghhost.normalize_host(host) if host else ghhost.github_host()
    settings_file = settings_file or st.user_env_file()
    open_browser = open_browser or webbrowser.open
    org, account = resolve_owner(org, repos, host, run)
    owner = f"organization {org}" if org else (account or "your personal account")
    login = org or account or (None if name else gac.gh_login(host, run))
    name = gac.choose_name(name, (DEFAULT_NAME, SHORT_NAME), login, host, get)

    say(f"Creating the renderer App '{name}' under {owner} on {host}.")
    if account and not org:
        say(f"  Sign in to {host} as {account} first: the App belongs to whoever creates it.")
    say(gac.name_hint(host))
    say("Step 1 of 2: click \"Create GitHub App\" on the page that opens.")
    code = gac.wait_for_code(
        gac.new_app_url(host, org), name, open_browser, say, timeout_s, manifest_path=MANIFEST_PATH
    )
    conv = gac.convert_code(code, host)
    app = save_renderer(conv, host, settings_file)
    say(f"Created App {app.app_id} ({app.slug}).")
    say(f"  private key   {st.display_path(app.key_path)} (mode 600)")
    say(f"  settings      {st.display_path(settings_file)}: {APP_ID_SETTING}={app.app_id}")

    target = ", ".join(repos) if repos else "the repositories that use team management"
    say(f"Step 2 of 2: install it on {target}, on the page that opens.")
    say(f"  {app.install_url}")
    open_browser(app.install_url)
    inst = wait_for_installation(app, conv["pem"], host, owner=account, timeout_s=timeout_s)
    where = "all repositories" if inst.selection == "all" else ", ".join(inst.repos) or "no repositories"
    say(f"Installed on {inst.account} ({where}).")

    # Explicit --repo wins; otherwise the repos the App was installed on. An
    # install on all repositories could be hundreds: an org shares the secrets
    # with all of them, and a personal account names its repos with --repo.
    targets = list(repos) or ([] if inst.selection == "all" else inst.repos)
    installed = {r.casefold() for r in inst.repos}
    missing = [r for r in repos if r.casefold() not in installed]
    if missing:
        raise gac.AppCreateError(
            f"The renderer App is not installed on {', '.join(missing)}. "
            f"Add these repositories at {app.install_url}, then set their secrets "
            'as shown under "Creating the renderer App" in docs/sciencehands/app.md.'
        )
    if not targets and (not org or inst.selection != "all"):
        say("No repositories to configure. Run the command again with --repo OWNER/REPO, or set the")
        say("  secrets by hand (see \"Creating the renderer App\" in docs/sciencehands/app.md).")
        return app

    say("Storing the App's id and key as Actions secrets:")
    set_secrets(
        app, conv["pem"], host,
        org=org, repos=targets, selection="selected" if targets else "all", say=say, run=run,
    )

    token = _gh_token(host, run)
    bypass_targets = targets
    if not bypass_targets:
        say("No installed repositories to configure for ruleset bypass.")
    elif token:
        say("Adding the App to the bypass list of rulesets that require pull requests:")
        for repo in bypass_targets:
            ensure_team_render_bypass(
                repo, token, app.app_id, api_base=ghhost.api_base(host),
                log=lambda m, r=repo: say(f"  {r}: {m.replace('[team-protection] ', '')}"),
            )
    else:
        say("Skipped the ruleset bypass: no `gh` login. The daemon adds it at startup when")
        say("  SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN (or GH_TOKEN) has repo admin.")
    say("Done. The team-roster workflow uses the App on its next run.")
    return app
