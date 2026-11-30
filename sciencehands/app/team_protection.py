"""Automate the branch-ruleset bypass for the team-render GitHub App.

So the render workflow can update generated files (``TEAM.md``, ``team.json``,
discussion state) on a protected default branch while the ScienceHands agent
account still needs PR approval, the dedicated renderer App must be on the
bypass list of any ruleset that requires pull requests. This adds it via the
repository rulesets REST API at daemon init.

Conservative and idempotent: it only *adds* the App to the ``bypass_actors`` of
existing branch rulesets that require PRs — it never creates rules, removes
rules, or touches other bypass actors. It no-ops (with a clear, actionable log)
when no renderer App is configured, the token lacks admin, the ruleset is
org-inherited (not editable via the repo API), or there is no PR-requiring
ruleset to bypass. Never raises.

Writing a ruleset bypass requires repo **admin**. The caller (``app.py``) passes
a dedicated admin-scoped provisioning token
(``SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN``) when set, so the App can stay
non-admin; otherwise it falls back to the App's token (and this
function logs how to fix the resulting 403/404).
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

import requests

from sciencehands import github_host as ghhost


def _headers(token: str) -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "sciencehands-team-protection",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _requires_pr(ruleset: Dict[str, Any]) -> bool:
    """True if this is an active branch ruleset that requires pull requests."""
    if (ruleset.get("target") or "branch") != "branch":
        return False
    if (ruleset.get("enforcement") or "active") != "active":
        return False
    return any((r.get("type") == "pull_request") for r in (ruleset.get("rules") or []))


def _has_app_bypass(ruleset: Dict[str, Any], app_id: int) -> bool:
    for a in ruleset.get("bypass_actors") or []:
        if (
            a.get("actor_type") == "Integration"
            and int(a.get("actor_id", -1)) == app_id
        ):
            return True
    return False


def _is_org_sourced(ruleset: Dict[str, Any]) -> bool:
    """True if this ruleset is inherited from the org (``source_type`` is
    ``Organization``). Such rulesets cannot be modified through the *repo*
    rulesets endpoint — they must be edited at the org level."""
    return (ruleset.get("source_type") or "Repository") == "Organization"


def _with_app_bypass(ruleset: Dict[str, Any], app_id: int) -> Dict[str, Any]:
    """A PUT body that preserves the ruleset and appends the App bypass actor."""
    bypass = list(ruleset.get("bypass_actors") or [])
    bypass.append(
        {"actor_id": app_id, "actor_type": "Integration", "bypass_mode": "always"}
    )
    return {
        "name": ruleset.get("name"),
        "target": ruleset.get("target", "branch"),
        "enforcement": ruleset.get("enforcement", "active"),
        "conditions": ruleset.get("conditions", {}),
        "rules": ruleset.get("rules", []),
        "bypass_actors": bypass,
    }


def ensure_team_render_bypass(
    repo: str,
    token: str,
    app_id: Any,
    *,
    api_base: Optional[str] = None,
    log: Callable[[str], None] = print,
) -> bool:
    """Add the renderer App ``app_id`` to the bypass list of every PR-requiring
    branch ruleset on ``repo`` (``owner/name``).

    Returns True if the App can bypass afterward (already present, just added,
    or nothing requires PRs), False if it could not be configured or, with a
    non-admin token that cannot see bypass lists, confirmed.
    """
    api_base = api_base or ghhost.api_base()
    if not app_id:
        log("[team-protection] no renderer App id configured; skipping bypass setup.")
        return False
    try:
        app_id_int = int(str(app_id).strip())
    except ValueError:
        log(f"[team-protection] invalid renderer App id {app_id!r}; skipping.")
        return False
    if not token:
        log("[team-protection] no token; skipping bypass setup.")
        return False

    base = api_base.rstrip("/")
    try:
        resp = requests.get(
            f"{base}/repos/{repo}/rulesets", headers=_headers(token), timeout=30
        )
    except Exception as e:  # noqa: BLE001 - best-effort, never fatal
        log(f"[team-protection] could not list rulesets: {e}")
        return False

    if resp.status_code in (403, 404):
        log(
            "[team-protection] token cannot read the repo's rulesets "
            f"({resp.status_code}); it is not a repo admin. Set "
            "SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN to an admin-scoped token "
            "(used only here, never injected into agent containers), make the bot "
            "account a repo admin, or add the renderer App to the bypass by hand."
        )
        return False
    if resp.status_code != 200:
        log(
            f"[team-protection] list rulesets failed: {resp.status_code} {resp.text[:200]}"
        )
        return False

    summaries = resp.json() if isinstance(resp.json(), list) else []
    pr_rulesets: List[Dict[str, Any]] = []
    for s in summaries:
        rid = s.get("id")
        if rid is None:
            continue
        full = requests.get(
            f"{base}/repos/{repo}/rulesets/{rid}", headers=_headers(token), timeout=30
        )
        if full.status_code == 200 and _requires_pr(full.json()):
            pr_rulesets.append(full.json())

    if not pr_rulesets:
        log(
            "[team-protection] no PR-requiring branch ruleset found; the renderer "
            "push is not blocked, nothing to configure."
        )
        return True

    ok = True
    changed = 0
    for full in pr_rulesets:
        rid, name = full.get("id"), full.get("name")
        if "bypass_actors" not in full:
            # GitHub leaves bypass_actors out of the ruleset for a token without
            # admin, so "absent" means "can't see", not "empty". A write would
            # 403 for the same reason, so don't attempt one; the bypass is usually
            # there already (`github-app create --renderer` adds it).
            log(
                f"[team-protection] cannot see the bypass list of ruleset '{name}' "
                f"(#{rid}) with this token (not a repo admin), so it is left as is. "
                f"`sciencehands github-app create --renderer` adds the renderer App "
                f"(Integration id {app_id_int}); to check: "
                f"gh api repos/{repo}/rulesets/{rid} --jq .bypass_actors"
            )
            ok = False
            continue
        if _has_app_bypass(full, app_id_int):
            continue
        # Org-inherited rulesets can't be edited via the repo endpoint (the PUT
        # would 404). Point the operator at the org settings instead.
        if _is_org_sourced(full):
            ok = False
            log(
                f"[team-protection] ruleset '{name}' (#{rid}) is org-level and "
                "cannot be modified via the repo API. Add the renderer App "
                f"(Integration id {app_id_int}) to its bypass once in the "
                "organization ruleset settings."
            )
            continue
        put = requests.put(
            f"{base}/repos/{repo}/rulesets/{rid}",
            headers=_headers(token),
            json=_with_app_bypass(full, app_id_int),
            timeout=30,
        )
        if put.status_code in (200, 201):
            changed += 1
            log(
                f"[team-protection] added renderer App {app_id_int} to bypass of "
                f"ruleset '{name}' (#{rid})."
            )
        elif put.status_code in (403, 404):
            # GitHub returns 404 (not 403) for ruleset writes the token isn't
            # authorized for — i.e. it can read the ruleset but is not a repo admin.
            ok = False
            log(
                f"[team-protection] cannot modify ruleset '{name}' (#{rid}): "
                f"{put.status_code} — the token is not a repo admin. Set "
                "SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN to an admin-scoped token "
                "(used only here, never injected into agent containers), or add the "
                "renderer App "
                f"(Integration id {app_id_int}) to the bypass by hand."
            )
        else:
            ok = False
            log(
                f"[team-protection] failed to update ruleset '{name}' (#{rid}): "
                f"{put.status_code} {put.text[:200]}"
            )

    if changed == 0 and ok:
        log("[team-protection] renderer App already on all PR-requiring bypass lists.")
    return ok
