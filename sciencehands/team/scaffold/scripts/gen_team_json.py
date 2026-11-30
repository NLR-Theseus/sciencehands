"""Generate a starter ``team.json`` for a repo.

The default roster is exactly: one ScienceHands **coadvisor** (AI) and one
**Contributor** row per human contributor to the repo — each human carrying
their GitHub handle in ``github_id`` so ``render_team_md.py`` can link
profiles and ``sync_issue_assignments.py`` can map issue assignments. No
cosolver is seeded; cosolvers are created on demand when the coadvisor
delegates work for an Issue, and added to the roster then.

Used once at coadvisor session startup (see ``install.sh``) to seed a repo
that has no ``team.json`` yet. Contributors come from the GitHub REST API;
if the API is unavailable (no token / no access) it still emits the coadvisor
row so the workflow has something valid to render.

Usage:
    gen_team_json.py <owner/repo> [output_path]

Env:
    GH_TOKEN / GITHUB_TOKEN   token with read access to the repo's contributors
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

def _api_base() -> str:
    """REST base URL. GitHub Actions sets GITHUB_API_URL on github.com and GitHub
    Enterprise alike; outside Actions (the daemon imports this module too) it is
    derived from SCIENCEHANDS_GITHUB_HOST the same way sciencehands.github_host does,
    duplicated here because the scaffold scripts must stay standalone."""
    explicit = os.environ.get("GITHUB_API_URL") or os.environ.get("GITHUB_API_BASE")
    if explicit:
        return explicit.rstrip("/")
    host = (
        os.environ.get("SCIENCEHANDS_GITHUB_HOST") or os.environ.get("GH_HOST") or "github.com"
    ).strip().lower()
    # Accept the same spellings github_host.normalize_host does: a pasted URL, a
    # trailing slash, or a GHE Cloud tenant's api. host.
    host = host.split("://", 1)[-1].split("/", 1)[0]
    if host.startswith("api.") and host != "api.github.com":
        host = host[len("api."):]
    if host in ("", "github.com", "api.github.com"):
        return "https://api.github.com"
    if host.endswith(".ghe.com"):
        return f"https://api.{host}"
    return f"https://{host}/api/v3"

# Service / agent accounts that commit to repos but should be represented by the
# AI coadvisor/cosolver rows, not listed as human contributors.
_AGENT_LOGINS = {"openhands-agent", "sciencehands", "sciencehands-bot"}


def _is_agent_account(login: str) -> bool:
    low = login.lower()
    return low in _AGENT_LOGINS or low.endswith("[bot]")


def _get(url: str, token: str):
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "sciencehands-team-seed",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read()), resp.headers.get("Link")


def _next_link(link_header):
    if not link_header:
        return None
    for part in link_header.split(","):
        seg = [s.strip() for s in part.split(";")]
        if len(seg) >= 2 and seg[1] == 'rel="next"':
            return seg[0].strip("<>")
    return None


def repo_contributors(owner: str, repo: str, token: str) -> list[str]:
    """Logins of the repo's human contributors (commit authors), de-duplicated.

    Uses the ``/contributors`` endpoint (who actually committed) rather than
    ``/collaborators`` (everyone with access, which on an org repo balloons to
    the whole org). Bot accounts and anonymous (login-less) contributors are
    skipped.
    """
    logins: list[str] = []
    url = f"{_api_base()}/repos/{owner}/{repo}/contributors?per_page=100&anon=0"
    while url:
        try:
            items, link = _get(url, token)
        except urllib.error.HTTPError as e:
            print(
                f"[team-seed] contributors lookup failed (HTTP {e.code}); "
                f"seeding AI-only roster.",
                file=sys.stderr,
            )
            break
        except urllib.error.URLError as e:
            print(
                f"[team-seed] contributors lookup failed ({e}); seeding AI-only roster.",
                file=sys.stderr,
            )
            break
        for it in items:
            login = it.get("login")
            if login and it.get("type") != "Bot" and not _is_agent_account(login):
                logins.append(login)
        url = _next_link(link)

    seen: set[str] = set()
    deduped: list[str] = []
    for login in logins:
        if login.lower() not in seen:
            seen.add(login.lower())
            deduped.append(login)
    return deduped


def member(
    pid: str,
    person_type: str,
    advisor_id: str,
    github_id: str,
    consult: str,
    limits: str,
) -> dict:
    return {
        "id": pid,
        "personType": person_type,
        "advisorIds": [advisor_id] if advisor_id else [],
        "github_id": github_id,
        "plan": {"githubBranch": "", "githubIssues": ""},
        "metadata": {"consultOn": consult, "knownLimitations": limits},
    }


def build_roster(human_logins: list[str]) -> list[dict]:
    """coadvisor + one Contributor row per human, in that order.

    No cosolver is seeded: cosolvers are created on demand when the coadvisor
    delegates work for a GitHub Issue, and added to the roster at that point.
    """
    # Named, path-safe ids: the coadvisor uses a fixed slug, humans use their
    # GitHub login (already unique + path-safe). No pNNN. (AI Identities are
    # recruited on demand with their role name as the id, not seeded here.)
    coadvisor_id = "ScienceHands-Coadvisor"
    first_human_id = human_logins[0] if human_logins else ""

    people = [
        member(
            coadvisor_id,
            "AI",
            first_human_id,
            "",
            "Team coordination, hypothesis framing, research planning",
            "Cannot run experiments or make final decisions without human sign-off",
        ),
    ]
    for login in human_logins:
        people.append(
            member(
                login,
                "Human",
                "",
                login,
                "",
                "",
            )
        )
    return people


def main() -> None:
    if len(sys.argv) < 2:
        sys.exit("usage: gen_team_json.py <owner/repo> [output_path]")
    slug = sys.argv[1]
    out_path = sys.argv[2] if len(sys.argv) > 2 else "team.json"
    if "/" not in slug:
        sys.exit(f"expected <owner/repo>, got: {slug!r}")
    owner, repo = slug.split("/", 1)

    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    humans = repo_contributors(owner, repo, token) if token else []

    people = build_roster(humans)
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(json.dumps(people, indent=2) + "\n")
    print(
        f"[team-seed] wrote {out_path}: {len(people)} members "
        f"({len(humans)} human contributor(s) + coadvisor)"
    )


if __name__ == "__main__":
    main()
