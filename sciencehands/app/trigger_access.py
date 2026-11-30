"""Who may trigger agents: a minimum GitHub ``author_association``.

GitHub tags every issue, PR, comment and discussion post with the author's
relationship to the repo (``author_association``). A polled trigger is accepted
only when that relationship is at least ``SCIENCEHANDS_TRIGGER_MIN_ASSOCIATION``
(default ``CONTRIBUTOR``). On a public repo the minimum is never looser than
``COLLABORATOR``, since anyone can post there.

GitHub can under-report: an org member whose membership is private may show as
``CONTRIBUTOR`` or ``NONE``. So when ``COLLABORATOR`` would be enough, a weaker
association is checked once more with the collaborators API, and a user with
access counts as ``COLLABORATOR``.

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
MENTION_KINDS = {"mention_comment", "discussion_comment"}
#: Polled triggers with no GitHub author. Pushing a tag already needs write access.
UNAUTHORED_KINDS = {"tag_created"}

_WHO = {
    "OWNER": "the repository owner",
    "MEMBER": "members of the owning organization",
    "COLLABORATOR": "collaborators and organization members",
    "CONTRIBUTOR": "people who have contributed to the repository, collaborators and organization members",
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
        self._collaborator: Dict[str, Tuple[bool, float]] = {}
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

    def _is_collaborator(self, gh: Any, login: str) -> bool:
        cached = self._collaborator.get(login)
        if cached is not None and self._fresh(cached[1]):
            return cached[0]
        try:
            status = gh.get_raw(f"/repos/{self.repo}/collaborators/{login}").status_code
        except RequestException as exc:
            logger.warning("collaborator check for %s failed: %s", login, exc)
            status = None
        if status not in (204, 404, None):
            logger.warning("collaborator check for %s returned HTTP %s", login, status)
        found = status == 204
        self._collaborator[login] = (found, self._clock())
        return found

    def allows(self, gh: Any, trigger: Trigger, minimum: str) -> bool:
        if rank(trigger.author_association) <= rank(minimum):
            return True
        if rank(minimum) < rank("COLLABORATOR"):
            return False  # proving collaborator access would not be enough
        login = (trigger.actor or "").strip()
        if not login:
            return False  # no author to look up (e.g. a deleted account)
        return self._is_collaborator(gh, login)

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
            print(
                f"[{_now_iso()}] access: ignored trigger {trig.key} from {trig.actor} "
                f"({trig.author_association or 'unknown'}; this repo needs {minimum} or above)"
            )
            mention = trig.kind in MENTION_KINDS or trig.is_user_mention
            login = (trig.actor or "").strip().lower()
            if dry_run or not mention or not login or trig.number is None or not self._should_notify(login):
                continue
            try:
                post_reply(gh, trigger_to_dict(trig), notice_body(minimum))
            except (KeyError, TypeError, RuntimeError, RequestException) as exc:
                logger.warning("access notice for %s failed: %s", trig.key, exc)
        return kept
