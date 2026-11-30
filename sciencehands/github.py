from typing import List, Optional, Dict, Any
import os
import time
import subprocess
import requests
import shutil
import re
from urllib.parse import urlparse
from pathlib import Path
import warnings

from sciencehands.common import run
from sciencehands.github_host import api_base, gh_cli_env, github_host, is_dotcom, web_url

#: Path (inside agent containers) of the rotating GitHub App installation token
#: published by the daemon. Its *directory* is bind-mounted, so a rotation on the
#: host is visible immediately to every running agent. Overridable for host-side
#: callers / tests via SCIENCEHANDS_GH_TOKEN_FILE.
GH_TOKEN_FILE_ENV = "SCIENCEHANDS_GH_TOKEN_FILE"
DEFAULT_GH_TOKEN_FILE = "/run/sciencehands_auth/gh_token"

#: Where the daemon publishes on the HOST. DEFAULT_GH_TOKEN_FILE above is the
#: in-container mount point of this same directory, so host-side tools looking
#: only at that path never find the running daemon's token.
HOST_AUTH_DIR_ENV = "SCIENCEHANDS_AUTH_DIR"
DEFAULT_HOST_AUTH_DIR = "~/.sciencehands_auth"
#: Ignore a published token file older than this (see _rotating_token).
STALE_TOKEN_FILE_S = 55 * 60

# Cost footer appended by tools/communication.py when posting Issue/PR/Discussion
# comments, e.g. "\n\n---\n💰 **Token usage (Conversation abc123...):** prompt=..."
_TOKEN_USAGE_FOOTER_RE = re.compile(
    r"\n*-{3,}\n💰\s*\*\*Token usage[^\n]*", re.IGNORECASE
)


def gh_auth_login_if_needed(debug: list) -> Dict[str, Any]:
    """
    Use helpers.gh() for status; use stdin for --with-token.
    Use the currently resolved token, including a rotating App token when present.
    """
    status = {
        "gh_present": False,
        "already_authed": False,
        "attempted": False,
        "success": False,
        "reason": "",
    }

    gh_bin = shutil.which("gh")
    if not gh_bin:
        status["reason"] = "gh not found in PATH"
        debug.append("gh: not found")
        return status
    status["gh_present"] = True

    # Check current status
    try:
        out = gh(["auth", "status"], timeout=10)
        if out.returncode == 0:
            status["already_authed"] = True
            status["success"] = True
            debug.append("gh: already authenticated")
            return status
        else:
            debug.append(
                f"gh: status rc={out.returncode} stderr={out.stderr.strip() if out.stderr else ''}"
            )
    except Exception as e:
        debug.append(f"gh auth status error: {e}")

    token = load_github_token() or ""
    if not token:
        status["reason"] = (
            "No GitHub token available; skipping non-interactive gh login"
        )
        debug.append("gh: token missing; skipped login")
        return status

    try:
        status["attempted"] = True
        proc = subprocess.run(
            # `gh` assumes github.com unless told the configured host.
            [gh_bin, "auth", "login", "--with-token"]
            + ([] if is_dotcom() else ["--hostname", github_host()]),
            input=token,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
        )
        if proc.returncode == 0:
            status["success"] = True
            debug.append("gh: login succeeded via --with-token")
        else:
            status["reason"] = (
                proc.stderr or proc.stdout or ""
            ).strip() or "gh login failed"
            debug.append(f"gh: login failed ({status['reason']})")
    except subprocess.TimeoutExpired:
        status["reason"] = "gh login timeout"
        debug.append("gh: login timeout")
    except Exception as e:
        status["reason"] = f"gh login exception: {e}"
        debug.append(f"gh: login exception {e}")

    return status

def git(
    args: List[str], cwd: Optional[str] = None, timeout: int = 120
) -> subprocess.CompletedProcess:
    return run(["git", *args], cwd=cwd, timeout=timeout)


def gh(
    args: List[str],
    cwd: Optional[str] = None,
    timeout: int = 30,
    env: Optional[dict] = None,
    quiet: bool = False,
) -> subprocess.CompletedProcess:
    """Run the ``gh`` CLI using the *currently resolved* GitHub token.

    ``gh`` picks up GH_TOKEN/GITHUB_TOKEN from the environment, but that env is a
    container-start snapshot — and ``secrets.env`` can override it with a different
    identity. Without this, objects created through the CLI (issues, sub-issues,
    assignments) end up authored by whatever token happened to be in the env, while
    API calls that go through ``load_github_token`` use the App installation token:
    the same run would show two different authors. Resolving here also keeps the CLI
    working after an App token rotates mid-session.

    An explicit ``env`` preserves host-side identity overrides. In App-auth agent
    containers, the gh wrapper ignores explicit GH_TOKEN/GITHUB_TOKEN overrides
    and uses the rotating token file; other environment settings still apply.
    Containers without that wrapper (the simulated advisor's own token) honor
    explicit credentials.
    """
    # NOTE: For App-auth calls inside an agent container, this is redundant
    # because of the gh binary wrapper that already sets the token appropriately.
    if env is None:
        token = load_github_token()
        # The token under both names gh reads, plus GH_HOST and the enterprise
        # token names when this deployment is not on github.com.
        extra = gh_cli_env(token or None)
        env = {**os.environ, **extra} if extra else None
    elif (
        Path("/.dockerenv").exists()
        and (shutil.which("gh", path=env.get("PATH", os.defpath)) or "").endswith("/.sciencehands/bin/gh")
    ):
        warnings.warn(
            "The App-auth container gh wrapper overrides explicit GitHub credentials "
            "in argument `env` with the rotating App token; other environment settings still apply.",
            RuntimeWarning,
            stacklevel=2,
        )
    return run(["gh", *args], cwd=cwd, timeout=timeout, env=env, quiet=quiet)


def gh_get(path: str, token: str, accept: str = "application/vnd.github+json") -> Any:
    url = f"{api_base()}{path}"
    r = requests.get(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": accept,
            "User-Agent": "sciencehands-local-daemon",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        timeout=60,
    )
    if r.status_code != 200:
        raise RuntimeError(f"GitHub GET {path} failed: {r.status_code} {r.text}")
    return r.text if "diff" in accept else r.json()


def fetch_issue_thread(
    owner: str, repo_name: str, issue_number: int, token: str
) -> Dict[str, Any]:
    issue = gh_get(f"/repos/{owner}/{repo_name}/issues/{issue_number}", token)
    comments = gh_get(
        f"/repos/{owner}/{repo_name}/issues/{issue_number}/comments", token
    )
    return {"issue": issue, "comments": comments}


def _strip_token_usage_footer(text: Optional[str]) -> str:
    """Strip cost-tracking footers from GitHub comment text before it's folded
    into a prompt, so agents aren't re-fed their own token/cost accounting."""
    if not text:
        return text or ""
    return _TOKEN_USAGE_FOOTER_RE.sub("", text).rstrip()


def format_issue_thread(thread: Dict[str, Any], use_thread: bool = True) -> str:
    issue = thread["issue"]
    comments = thread["comments"]
    parts = []
    parts.append(f"### Issue #{issue['number']}: {issue.get('title', '')}")
    parts.append(f"Author: {(issue.get('user') or {}).get('login', 'unknown')}")
    parts.append(f"State: {issue.get('state', 'unknown')}")
    labels = [l.get("name", "") for l in (issue.get("labels") or [])]
    if labels:
        parts.append(f"Labels: {', '.join(labels)}")
    parts.append(f"\n{_strip_token_usage_footer(issue.get('body', '')) or '(no body)'}")
    if comments and use_thread:
        # every comment BUT the last
        comments_to_show = comments[:-1]
        parts.append(f"\n--- Thread ({len(comments_to_show)} comments) ---")
        for c in comments_to_show:
            author = (c.get("user") or {}).get("login", "unknown")
            parts.append(f"\n**{author}** ({c.get('created_at', '')}):")
            parts.append(_strip_token_usage_footer(c.get("body", "")))
    return "\n".join(parts)


def post_comment(
    owner: str, repo_name: str, issue_number: int, body: str, token: str
) -> None:
    """Post a comment to a GitHub issue.."""
    url = f"{api_base()}/repos/{owner}/{repo_name}/issues/{issue_number}/comments"
    r = requests.post(
        url,
        json={"body": body},
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "sciencehands-local-daemon",
        },
        timeout=30,
    )
    if r.status_code not in (200, 201):
        raise RuntimeError(
            f"GitHub POST /repos/{owner}/{repo_name}/issues/{issue_number}/comments "
            f"failed: {r.status_code} {r.text}"
        )


def _rotating_token() -> str:
    """Read the daemon-published installation token, or "" if unavailable.

    Checks the in-container mount first, then the host publish directory, so the
    same call works inside an agent and in a CLI on the host. Absent entirely
    for the simulated advisor's own token, so callers just fall through to the env.
    """
    explicit = (os.getenv(GH_TOKEN_FILE_ENV) or "").strip()
    if explicit:
        candidates = [explicit]
    else:
        auth_dir = (os.getenv(HOST_AUTH_DIR_ENV) or DEFAULT_HOST_AUTH_DIR).strip()
        candidates = [DEFAULT_GH_TOKEN_FILE]
        if auth_dir:
            candidates.append(str(Path(auth_dir).expanduser() / "gh_token"))
    for path in candidates:
        f = Path(path)
        try:
            token = f.read_text().strip()
            age_s = time.time() - f.stat().st_mtime
        except OSError:
            continue
        if not token:
            continue
        # Installation tokens live 1h and the daemon re-mints at 10 min remaining,
        # so a live file is never older than ~50 min. Anything older is a leftover
        # from a stopped daemon: using it means confident 401s instead of falling
        # through to a credential that still works.
        if age_s > STALE_TOKEN_FILE_S:
            continue
        return token
    return ""


def load_github_token() -> str | None:
    """
    Load the GitHub token to use for API requests.

    The resolution order is:
    1. The rotating GitHub App installation token published by the daemon.
    2. The explicit environment variables GITHUB_TOKEN or GH_TOKEN. GITHUB_TOKEN takes precedence over GH_TOKEN.
    3. The /run/secrets/secrets.env file.

    Returns:
        The resolved GitHub token as a string, or None if no token is found.
    """
    # 1. The rotating installation-token file, when present. Checked FIRST because
    #    env vars are a snapshot taken at container start: a GitHub App
    #    installation token expires after ~1h, so the env copy goes stale while
    #    this file keeps being refreshed by the daemon. Reading at point-of-use is
    #    what keeps long-lived agents authenticated without any agent involvement.
    rotating = _rotating_token()
    if rotating:
        return rotating

    # 2. Explicit env already set in the current process (a pre-minted App token,
    #    the simulated advisor's own token, or the
    #    start-of-container snapshot).
    token = (os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN") or "").strip()
    if token:
        return token

    # 3. Fall back to /run/secrets/secrets.env
    secrets_path = Path("/run/secrets/secrets.env")
    if secrets_path.exists():
        for line in secrets_path.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key in {"GITHUB_TOKEN", "GH_TOKEN"} and value:
                return value

    return None


def resolve_github_token_from_host(repo: str = "") -> tuple:
    """Token for a HOST-SIDE tool, minting one from the App if needed.

    ``load_github_token`` only ever *reads* — it finds a token in the env or a token
    the daemon already published. A standalone CLI configured for GitHub App auth
    has neither: the minting lives in the daemon's startup path, so without this
    the CLI reports "no GitHub token available" while ``SCIENCEHANDS_GH_APP_*`` is
    plainly set.

    Returns ``(token, source)`` where source is one of ``"env-or-file"``,
    ``"github-app"``, or ``""`` when nothing is configured. ``repo`` is only used
    to resolve the App installation when it is not pinned by env.
    """
    # App config wins when present, matching the daemon (setup_github_auth: "the
    # App token supersedes it"). Minting is authoritative and always fresh; the
    # published file is a cache for agent containers, which have no private key.
    # Imported lazily: those containers import this module and have no reason to
    # pull in the JWT/crypto stack.
    try:
        from sciencehands.app.gh_app_auth import InstallationTokenManager
    except ImportError:
        InstallationTokenManager = None

    if InstallationTokenManager is not None:
        manager = InstallationTokenManager.from_env(repo=repo)
        if manager is not None:
            return manager.current(), "github-app"

    token = load_github_token()
    if token:
        return token, "env-or-file"
    return None, ""


def parse_issue_parts(issue_url: str) -> tuple[str, str, int]:
    parsed = urlparse(issue_url)
    parts = [p for p in parsed.path.split("/") if p]

    if len(parts) < 4 or parts[2] != "issues":
        raise ValueError(f"Invalid GitHub issue URL: {issue_url}")

    owner = parts[0]
    repo_name = parts[1]

    try:
        issue_number = int(parts[3])
    except ValueError as e:
        raise ValueError(f"Invalid issue number in URL: {issue_url}") from e

    return owner, repo_name, issue_number


def post_subissue(
    parent_issue_url, repo, title, body_full, labels_csv=None
) -> Dict[str, Any]:
    # --- Create the sub-issue via `gh sub-issue create` ---
    debug_info: List[str] = []
    child_url = None
    try:
        cmd = [
            "sub-issue",
            "create",
            "--parent",
            parent_issue_url,
            "--title",
            title,
            "--body",
            body_full,
            # "--label",
            # labels_csv,
        ]
        cmd += ["--repo", repo]

        debug_info.append(f"GitHub CLI (sub-issue create): {' '.join(cmd[:6])}...")
        debug_info.append(f"Title: {title}")
        debug_info.append(f"Body length: {len(body_full)} chars")
        debug_info.append(
            f"Github token present: {bool(os.getenv('GITHUB_TOKEN') or os.getenv('GH_TOKEN'))}"
        )

        out = gh(cmd, timeout=90)
        if out.returncode != 0:
            err = out.stderr or "gh sub-issue create failed"
            return {
                "success": False,
                "blocked": True,
                "needs_user_input": True,
                "debug_info": debug_info + [f"stderr: {err}"],
                "awaiting": {
                    "error": err,
                    "choices": ["retry", "abort"],
                    "suggestions": [
                        "Run `gh auth status`",
                        "Verify GITHUB_TOKEN / repo permissions",
                        "Validate parent issue URL or number",
                        "Check `gh sub-issue --help`",
                    ],
                },
            }

        # Parse the URL from the output
        raw_output = (out.stdout or "").strip()
        debug_info.append(f"Raw sub-issue output: {raw_output}")

        web = web_url()
        url_match = re.search(rf"{re.escape(web)}/[^\s]+", raw_output)

        if url_match:
            child_url = url_match.group(0)
        else:
            if raw_output.startswith(f"{web}/"):
                child_url = raw_output
            else:
                issue_num_match = re.search(r"#(\d+)", raw_output)
                if issue_num_match and repo:
                    issue_num = issue_num_match.group(1)
                    child_url = f"{web}/{repo}/issues/{issue_num}"
                else:
                    debug_info.append(
                        f"WARNING: Could not parse URL from output: {raw_output}"
                    )
                    child_url = raw_output

        debug_info.append(f"Parsed sub-issue URL: {child_url}")

        return {
            "success": True,
            "url": child_url,
            "debug_info": debug_info,
        }

    except subprocess.TimeoutExpired:
        return {
            "success": False,
            "blocked": True,
            "needs_user_input": True,
            "debug_info": debug_info,
            "awaiting": {
                "error": "GitHub CLI timeout",
                "choices": ["retry", "abort"],
            },
        }
