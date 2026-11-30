#!/usr/bin/env python3
"""Mint a GitHub App installation access token (the value to use as GH_TOKEN).

Unlike a bare JWT — which only authenticates app-level endpoints — the token this
prints (``ghs_…``) can call repo REST/GraphQL APIs and push over HTTPS. It is
valid for one hour.

    # resolve the installation automatically from the repo
    python scripts/gh_app_token.py --pem ~/keys/sciencehands.pem \
        --client-id Iv23xxxxxxxx --repo OWNER/REPO

    # or straight from the env used by run_app.sh
    python scripts/gh_app_token.py --repo OWNER/REPO

    # export it into your shell
    export GH_TOKEN="$(python scripts/gh_app_token.py --repo owner/name --quiet)"

Env fallbacks: SCIENCEHANDS_GH_APP_CLIENT_ID, SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH,
SCIENCEHANDS_GH_APP_INSTALLATION_ID.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sciencehands.app.gh_app_auth import (  # noqa: E402
    GhAppAuthError,
    InstallationTokenManager,
    mint_jwt,
    resolve_installation_id,
)


def main() -> int:
    ap = argparse.ArgumentParser(description="Mint a GitHub App installation token")
    ap.add_argument("--pem", help="Path to the App private key (.pem)")
    ap.add_argument("--client-id", help="App Client ID (or numeric App ID)")
    ap.add_argument("--repo", default="", help="owner/name — resolves the installation id")
    ap.add_argument("--installation-id", type=int, default=None)
    ap.add_argument("--quiet", action="store_true", help="Print only the token")
    ap.add_argument("--show-jwt", action="store_true",
                    help="Also print the intermediate app JWT (debugging only)")
    args = ap.parse_args()

    client_id = args.client_id or os.getenv("SCIENCEHANDS_GH_APP_CLIENT_ID", "")

    if args.pem:
        os.environ["SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH"] = args.pem

    if client_id:
        os.environ["SCIENCEHANDS_GH_APP_CLIENT_ID"] = client_id

    mgr = InstallationTokenManager.from_env(repo=args.repo)
    if mgr is None:
        return _fail(
            "GitHub App auth is not configured. Pass --pem/--client-id, or set "
            "SCIENCEHANDS_GH_APP_CLIENT_ID and SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH."
        )
    if args.installation_id is not None:
        mgr.installation_id = args.installation_id

    try:
        if args.show_jwt:
            print(f"JWT (app-level only): {mint_jwt(mgr.client_id, mgr.private_key_pem)}",
                  file=sys.stderr)
            if mgr.installation_id is None and args.repo:
                mgr.installation_id = resolve_installation_id(
                    mint_jwt(mgr.client_id, mgr.private_key_pem), args.repo
                )
        token = mgr.current()
    except GhAppAuthError as e:
        return _fail(str(e))

    if args.quiet:
        print(token)
        return 0

    expires = datetime.fromtimestamp(mgr.expires_at, timezone.utc).isoformat(timespec="seconds")
    print(f"installation_id : {mgr.installation_id}")
    print(f"expires_at      : {expires}  ({mgr.seconds_remaining() / 60:.0f} min)")
    print(f"token           : {token}")
    print("\nUse it as GH_TOKEN (valid ~1 hour):")
    print(f'  export GH_TOKEN="{token}"')
    print("\nReminder: when running as an App, also set SCIENCEHANDS_APP_SLUG=<app-slug>")
    print("so the daemon can recognize its own '<slug>[bot]' comments.")
    return 0


def _fail(msg: str) -> int:
    print(f"error: {msg}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
