"""Who may trigger agents: write access, or a looser opt-in.

GitHub tags every issue, PR, comment and discussion post with the author's
relationship to the repo (``author_association``). The minimum is
``SCIENCEHANDS_TRIGGER_MIN_ASSOCIATION`` (default ``CONTRIBUTOR``); on a public
repo it is never looser than ``COLLABORATOR``, since anyone can post there.

- ``NONE``: anyone.
- ``CONTRIBUTOR``: people with a merged commit or PR, or with write access.
- ``COLLABORATOR``: people with write access to the repo.
- ``MEMBER``: organization members with write access.
- ``OWNER``: the repository owner.

Write access is read from the collaborator permission API, which counts every
grant: direct, team, the organization's base permission and enterprise. So an
org member with write access need not be added as a collaborator, and a
collaborator or member with read access only cannot trigger agents.
``author_association`` alone can't show this: it does not say what access a
collaborator has, and a member whose membership is private may show as
``CONTRIBUTOR`` or ``NONE``.

Label triggers fire only when an issue or PR is created with the label, and
only people with triage access can set labels (or an issue template, which then
shows the author's own association), so checking the author covers them.

A denied direct mention gets one automated reply per user per hour, so the
author knows why nothing happened; other denied triggers are dropped quietly.
Internal triggers, tag pushes and the App's own bot are never checked.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from requests.exceptions import RequestException

from sciencehands.app.data_models import Trigger
from sciencehands.app.recovery_notifications import notice_marker, post_reply
from sciencehands.app.session_manager import trigger_to_dict
from sciencehands.app.trigger_rate_limit import limited_actor

logger = logging.getLogger(__name__)

#: Most trusted first. Values GitHub may report that aren't listed count as NONE.
ASSOCIATIONS = (
    "OWNER", "MEMBER", "COLLABORATOR", "CONTRIBUTOR",
    "FIRST_TIME_CONTRIBUTOR", "FIRST_TIMER", "MANNEQUIN", "NONE",
)
PUBLIC_REPO_MINIMUM = "COLLABORATOR"
NOTICE_INTERVAL = 3600.0
CACHE_SECONDS = 600.0
#: A failed permission lookup is retried sooner than a definite answer.
ERROR_CACHE_SECONDS = 60.0
#: Legacy permission values from the permission API (maintain reports as write).
WRITE_PERMISSIONS = {"admin", "write"}
MENTION_KINDS = {"mention_comment", "discussion_comment"}
#: Polled triggers with no GitHub author. Pushing a tag already needs write access.
UNAUTHORED_KINDS = {"tag_created"}

_WHO = {
    "OWNER": "the repository owner",
    "MEMBER": "members of the owning organization with write access to this repository",
    "COLLABORATOR": "people with write access to this repository",
    "CONTRIBUTOR": "people who have contributed to this repository or have write access to it",
    "NONE": "anyone",
}


def rank(association: Optional[str]) -> int:
    value = (association or "NONE").upper()
    return ASSOCIATIONS.index(value) if value in ASSOCIATIONS else ASSOCIATIONS.index("NONE")


def effective_minimum(configured: str, public: bool) -> str:
    """The stricter of the setting and, on a public repo, COLLABORATOR."""
    if public and rank(configured) > rank(PUBLIC_REPO_MINIMUM):
        return PUBLIC_REPO_MINIMUM
    return configured


def notice_body(minimum: str) -> str:
    return (
        "**ScienceHands: not available to you here.** On this repository, only "
        f"{_WHO.get(minimum, minimum)} can ask ScienceHands for work, so I'm not acting "
        "on this. This is an automated notice, not an agent reply.\n\n"
        + notice_marker("access")
    )


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class TriggerAccessPolicy:
    def __init__(
        self,
        repo: str,
        configured: str,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.repo = repo
        self.configured = configured.upper()
        self._clock = clock
        self._public: Optional[Tuple[bool, float]] = None
        #: login -> (permission, or None if the lookup failed; checked at).
        self._permission: Dict[str, Tuple[Optional[str], float]] = {}
        self._notified: Dict[str, float] = {}

    def _fresh(self, checked_at: float) -> bool:
        return self._clock() - checked_at < CACHE_SECONDS

    def is_public(self, gh: Any) -> bool:
        """Repo visibility, re-read every 10 minutes. Unknown counts as public."""
        if self._public is not None and self._fresh(self._public[1]):
            return self._public[0]
        try:
            info = gh.get(f"/repos/{self.repo}")
            public = (info.get("visibility") or ("private" if info.get("private") else "public")) == "public"
        except (RuntimeError, RequestException, AttributeError) as exc:
            logger.warning("could not read %s visibility, treating it as public: %s", self.repo, exc)
            public = True
        self._public = (public, self._clock())
        return public

    def minimum(self, gh: Any) -> str:
        return effective_minimum(self.configured, self.is_public(gh))

    def permission(self, gh: Any, login: str) -> Optional[str]:
        """The author's legacy permission (admin, write, read, none); None if unknown."""
        cached = self._permission.get(login.lower())
        if cached is not None:
            ttl = CACHE_SECONDS if cached[0] is not None else ERROR_CACHE_SECONDS
            if self._clock() - cached[1] < ttl:
                return cached[0]
        found: Optional[str] = None
        try:
            resp = gh.get_raw(f"/repos/{self.repo}/collaborators/{login}/permission")
            if resp.status_code == 200:
                found = str((resp.json() or {}).get("permission") or "none").lower()
            elif resp.status_code == 404:
                found = "none"  # no such user, or no access GitHub will tell us about
            else:
                logger.warning("permission check for %s returned HTTP %s", login, resp.status_code)
        except (RequestException, ValueError) as exc:
            logger.warning("permission check for %s failed: %s", login, exc)
        self._permission[login.lower()] = (found, self._clock())
        return found

    def _has_write(self, gh: Any, login: str) -> bool:
        return self.permission(gh, login) in WRITE_PERMISSIONS

    def allows(self, gh: Any, trigger: Trigger, minimum: str) -> bool:
        association = (trigger.author_association or "NONE").upper()
        if minimum == "NONE" or association == "OWNER":
            return True
        if minimum == "OWNER":
            return False
        if minimum == "CONTRIBUTOR" and association == "CONTRIBUTOR":
            return True  # a merged commit or PR; the documented opt-in
        if minimum == "MEMBER" and association != "MEMBER":
            return False  # membership can't be confirmed without the org Members permission
        login = (trigger.actor or "").strip()
        if not login:
            return False  # no author to look up (e.g. a deleted account)
        return self._has_write(gh, login)

    def _should_notify(self, login: str) -> bool:
        now = self._clock()
        last = self._notified.get(login)
        if last is not None and now - last < NOTICE_INTERVAL:
            return False
        self._notified[login] = now
        return True

    def filter(
        self, triggers: List[Trigger], gh: Any, *, self_login: str, dry_run: bool = False,
    ) -> List[Trigger]:
        """Return the triggers whose authors may start agents; tell denied mentioners why."""
        def exempt(trig: Trigger) -> bool:
            # Tag pushes carry no author; internal actors contain ":". A post
            # whose author GitHub did not return is checked, not waved through.
            if trig.kind in UNAUTHORED_KINDS:
                return True
            if not (trig.actor or "").strip():
                return False
            return limited_actor(trig) in (None, self_login.lower())

        if all(exempt(t) for t in triggers):
            return triggers
        minimum = self.minimum(gh)
        if minimum == "NONE":
            return triggers
        kept: List[Trigger] = []
        for trig in triggers:
            if exempt(trig) or self.allows(gh, trig, minimum):
                kept.append(trig)
                continue
            login = (trig.actor or "").strip()
            cached = self._permission.get(login.lower()) if login else None
            access = f", {cached[0] or 'unknown'} access" if cached else ""
            print(
                f"[{_now_iso()}] access: ignored trigger {trig.key} from {trig.actor} "
                f"({trig.author_association or 'unknown'}{access}; this repo needs {minimum})"
            )
            mention = trig.kind in MENTION_KINDS or trig.is_user_mention
            login = login.lower()
            if dry_run or not mention or not login or trig.number is None or not self._should_notify(login):
                continue
            try:
                post_reply(gh, trigger_to_dict(trig), notice_body(minimum))
            except (KeyError, TypeError, RuntimeError, RequestException) as exc:
                logger.warning("access notice for %s failed: %s", trig.key, exc)
        return kept
