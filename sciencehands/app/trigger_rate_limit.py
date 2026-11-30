"""Per-user cap on the triggers the poller accepts from GitHub.

Each comment, mention, or labelled issue/PR from a GitHub user becomes a
trigger, and each trigger costs an agent turn. Without a cap, a burst of
posts from one account (a script, a spammer on a public target repo) queues
that many turns. The limiter admits at most ``limit`` triggers per user in any
``window``-second span. A trigger over the cap is dropped, not queued, and the
user gets one automated reply per window saying to wait and post again.

Only triggers polled from GitHub are counted. Internal triggers (heartbeat,
agent-to-agent notifications, ``daemon:``/``coadvisor:`` actors), tag pushes
(no actor) and replays of already-admitted triggers are never limited.
"""

from __future__ import annotations

import logging
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Callable, Deque, Dict, Iterable, List, Optional

from requests.exceptions import RequestException

from sciencehands.app.data_models import Trigger
from sciencehands.app.recovery_notifications import notice_marker, post_reply
from sciencehands.app.session_manager import trigger_to_dict

logger = logging.getLogger(__name__)

WINDOW_SECONDS = 60.0


def limited_actor(trigger: Trigger) -> Optional[str]:
    """The GitHub login a trigger counts against, or None if it is not limited."""
    actor = (trigger.actor or "").strip()
    # Internal actors look like "daemon:heartbeat" or "coadvisor:<session>";
    # GitHub logins cannot contain ":".
    if not actor or ":" in actor:
        return None
    return actor.lower()


def notice_body(limit: int, window: float) -> str:
    seconds = int(window)
    return (
        "**ScienceHands: rate limit reached.** I'm not acting on this comment: "
        f"each user can send at most {limit} requests per {seconds} seconds. "
        "Please wait a minute, then post it again. "
        "This is an automated notice, not an agent reply.\n\n"
        + notice_marker("rate-limit")
    )


class TriggerRateLimiter:
    """Sliding-window count of admitted triggers per user, in memory.

    State lives only as long as the daemon: a restart takes longer than the
    window, so nothing is lost by not persisting it.
    """

    def __init__(
        self,
        limit: int,
        window: float = WINDOW_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.limit = limit
        self.window = window
        self._clock = clock
        self._admitted: Dict[str, Deque[float]] = {}
        self._notified: Dict[str, float] = {}

    @property
    def enabled(self) -> bool:
        return self.limit > 0

    def _prune(self, actor: str, now: float) -> Deque[float]:
        times = self._admitted.setdefault(actor, deque())
        while times and now - times[0] >= self.window:
            times.popleft()
        return times

    def admit(self, actor: str) -> bool:
        """Record and admit one trigger from ``actor``, unless over the cap."""
        if not self.enabled:
            return True
        now = self._clock()
        times = self._prune(actor, now)
        if len(times) >= self.limit:
            return False
        times.append(now)
        return True

    def should_notify(self, actor: str) -> bool:
        """True at most once per window per user, so the notice can't be spammed."""
        now = self._clock()
        last = self._notified.get(actor)
        if last is not None and now - last < self.window:
            return False
        self._notified[actor] = now
        return True

    def filter(
        self,
        triggers: List[Trigger],
        gh: Any,
        *,
        self_login: str,
        dry_run: bool = False,
    ) -> List[Trigger]:
        """Return the triggers within the cap; reply to users who went over it."""
        if not self.enabled:
            return triggers
        kept: List[Trigger] = []
        for trig in triggers:
            actor = limited_actor(trig)
            if actor is None or actor == self_login.lower() or self.admit(actor):
                kept.append(trig)
                continue
            print(
                f"[{datetime.now(timezone.utc).isoformat(timespec='seconds')}] "
                f"rate limit: dropped trigger {trig.key} from {trig.actor} "
                f"(over {self.limit} per {int(self.window)}s)"
            )
            if dry_run or not self.should_notify(actor) or trig.number is None:
                continue
            try:
                post_reply(gh, trigger_to_dict(trig), notice_body(self.limit, self.window))
            except (KeyError, TypeError, RuntimeError, RequestException) as exc:
                logger.warning("rate limit notice for %s failed: %s", trig.key, exc)
        return kept

    def collect(
        self,
        into: List[Trigger],
        pollers: Iterable[Callable[[], List[Trigger]]],
        gh: Any,
        *,
        self_login: str,
        dry_run: bool = False,
    ) -> None:
        """Run each poller and add its triggers within the cap to ``into``, in place.

        Each poller's triggers are counted as soon as it returns, so when a later
        poller raises, everything already in ``into`` has been counted: the
        daemon spools that list on error and replays it uncounted next cycle.
        """
        for poll in pollers:
            into.extend(self.filter(poll(), gh, self_login=self_login, dry_run=dry_run))
