"""Which GitHub this deployment talks to, derived from one setting.

ScienceHands used to spell out ``github.com`` / ``api.github.com`` wherever it
built a URL: REST and GraphQL endpoints, clone URLs, ``~/.git-credentials``,
links in comments, and the ``gh`` CLI's idea of its host. All of those now come
from here, so pointing a deployment at a GitHub Enterprise Server (say
``github.nlr.gov``) or a GitHub Enterprise Cloud tenant (``*.ghe.com``) is a
single setting, and a later move to another hosting service has one seam to cut.

Settings, highest precedence first:

    SCIENCEHANDS_GITHUB_HOST   the host name, e.g. ``github.com`` (default) or
                               ``github.nlr.gov``; a URL is accepted and reduced
                               to its host
    GH_HOST                    the ``gh`` CLI's own variable, honored as a fallback
    GITHUB_API_BASE            explicit REST base, for a host whose API does not
                               live at the conventional path; overrides the
                               derived value only

Deliberately free of ``sciencehands`` imports: it is read by the daemon, by the
runners, and by the MCP servers inside agent containers, some of which load
before the rest of the package.
"""

from __future__ import annotations

import os
import re
from typing import Dict, Optional, Tuple
from urllib.parse import urlparse

HOST_ENV = "SCIENCEHANDS_GITHUB_HOST"
API_BASE_ENV = "GITHUB_API_BASE"
DEFAULT_HOST = "github.com"

# scheme:// (optional), user[:password]@ (optional), host, then owner/repo with
# either ``/`` (https, ssh://) or ``:`` (scp-style ``git@host:owner/repo``).
_REPO_URL_RE = re.compile(
    r"^(?:[a-z][a-z0-9+.-]*://)?(?:[^@/\s]+@)?([^/:\s]+)[:/]+([^/\s]+)/([^/\s]+?)$",
    re.IGNORECASE,
)
_SLUG_RE = re.compile(r"^[^/\s]+/[^/\s]+$")


def normalize_host(raw: Optional[str]) -> str:
    """Reduce ``https://GitHub.NLR.gov/`` or ``github.nlr.gov`` to ``github.nlr.gov``."""
    h = (raw or "").strip()
    if "://" in h:
        h = urlparse(h).netloc or h
    h = h.strip().strip("/").lower()
    if h.startswith("api.") and h[len("api."):].endswith(".ghe.com"):
        # Someone pasted the API host of a GHE Cloud tenant; the web host is wanted.
        h = h[len("api."):]
    if h == "api.github.com":
        h = DEFAULT_HOST
    return h or DEFAULT_HOST


def github_host() -> str:
    """The configured host, ``github.com`` unless a setting says otherwise."""
    return normalize_host(os.environ.get(HOST_ENV) or os.environ.get("GH_HOST"))


def is_dotcom(host: Optional[str] = None) -> bool:
    return (host or github_host()) == DEFAULT_HOST


def web_url(host: Optional[str] = None) -> str:
    """``https://<host>`` with no trailing slash."""
    return f"https://{host or github_host()}"


def api_base(host: Optional[str] = None) -> str:
    """REST base URL for ``host`` (the configured host when omitted).

    github.com → ``https://api.github.com``; GitHub Enterprise Cloud with data
    residency (``<tenant>.ghe.com``) → ``https://api.<tenant>.ghe.com``; anything
    else is taken to be GitHub Enterprise Server → ``https://<host>/api/v3``.
    With no explicit ``host``, ``GITHUB_API_BASE`` wins when set.
    """
    if host is None:
        override = os.environ.get(API_BASE_ENV, "").strip()
        if override:
            return override.rstrip("/")
        host = github_host()
    host = normalize_host(host)
    if host == DEFAULT_HOST:
        return "https://api.github.com"
    if host.endswith(".ghe.com"):
        return f"https://api.{host}"
    return f"https://{host}/api/v3"


def graphql_url_for(rest_base: str) -> str:
    """GraphQL endpoint beside a REST base: GHES puts it at ``/api/graphql``, not
    under ``/api/v3``; github.com and GHE Cloud put it at ``<api host>/graphql``."""
    base = rest_base.rstrip("/")
    if base.endswith("/api/v3"):
        return base[: -len("/v3")] + "/graphql"
    return base + "/graphql"


def graphql_url(host: Optional[str] = None) -> str:
    return graphql_url_for(api_base(host))


def clone_url(repo: str, token: Optional[str] = None, host: Optional[str] = None) -> str:
    """HTTPS clone URL for ``owner/repo``, with the token embedded when given."""
    h = host or github_host()
    auth = f"x-access-token:{token}@" if token else ""
    return f"https://{auth}{h}/{repo}.git"


def credential_url(token: str, host: Optional[str] = None) -> str:
    """The line ``git credential-store`` wants in ``~/.git-credentials``."""
    return f"https://x-access-token:{token}@{host or github_host()}"


def parse_repo_url(url: str) -> Optional[Tuple[str, str]]:
    """``(host, "owner/repo")`` from an https, ssh, or scp-style git URL.

    Any embedded ``user:token@`` and a trailing ``.git`` are dropped. Returns None
    for anything else, including a bare ``owner/repo`` slug — see ``repo_slug``.
    """
    s = (url or "").strip().rstrip("/")
    if "://" not in s and "@" not in s:
        # A bare path such as ``a/b/c`` is not a URL, whatever the regex thinks.
        return None
    if s.endswith(".git"):
        s = s[:-4]
    if "://" in s:
        # Parse scheme URLs properly, so an https port (ghe.example:8443) stays
        # part of the host. An ssh port is the ssh daemon's, not the web host's.
        u = urlparse(s)
        parts = [p for p in u.path.split("/") if p]
        if not u.hostname or len(parts) != 2:
            return None
        host = u.hostname
        if u.port and u.scheme.lower() in ("http", "https"):
            host = f"{host}:{u.port}"
        return normalize_host(host), f"{parts[0]}/{parts[1]}"
    m = _REPO_URL_RE.match(s)
    if not m:
        return None
    host, owner, name = m.groups()
    return normalize_host(host), f"{owner}/{name}"


def repo_slug(url_or_slug: str) -> Optional[str]:
    """``owner/repo`` from a git URL or an already-bare slug; None if neither."""
    parsed = parse_repo_url(url_or_slug)
    if parsed:
        return parsed[1]
    s = (url_or_slug or "").strip().rstrip("/")
    return s if _SLUG_RE.match(s) else None


def gh_cli_env(token: Optional[str] = None, host: Optional[str] = None) -> Dict[str, str]:
    """Environment additions that make the ``gh`` CLI act on ``host`` as ``token``.

    ``GH_HOST`` steers every ``gh`` command at the host. ``GH_TOKEN`` only applies
    to github.com; for any other host ``gh`` reads ``GH_ENTERPRISE_TOKEN``, so the
    token is mirrored into both names. On github.com nothing host-related is
    added, which keeps existing deployments byte-for-byte unchanged — except
    when an inherited ``GH_HOST`` names another host (``SCIENCEHANDS_GITHUB_HOST``
    wins over it), or spells github.com as a URL: then ``GH_HOST=github.com`` is
    set so ``gh`` agrees with the REST calls and clones.
    """
    h = host or github_host()
    env: Dict[str, str] = {}
    if token:
        env["GH_TOKEN"] = token
        env["GITHUB_TOKEN"] = token
    if h != DEFAULT_HOST:
        env["GH_HOST"] = h
        env[HOST_ENV] = h
        if token:
            env["GH_ENTERPRISE_TOKEN"] = token
            env["GITHUB_ENTERPRISE_TOKEN"] = token
    elif os.environ.get("GH_HOST") and os.environ["GH_HOST"] != h:
        # Compared raw: gh wants a bare hostname, so an inherited
        # GH_HOST=https://github.com/ must be replaced too.
        env["GH_HOST"] = h
    return env
