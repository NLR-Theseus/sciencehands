"""Keep reminding the operator to merge the team-setup PR until it lands.

Team management stays inactive until the ``sciencehands/team-setup`` PR is
merged: GitHub only runs workflows from the default branch. ``install.sh``
prints one "ACTION REQUIRED" line when it opens the PR, and that line scrolls
away under the rest of the daemon's startup output. This module repeats the
reminder after the startup banner and every few minutes while polling, then
says once when the PR is merged or closed.
"""

from __future__ import annotations

import time
from typing import Any, Callable, Optional

#: The branch ``team/scaffold/install.sh`` pushes and opens the setup PR from.
SETUP_BRANCH = "sciencehands/team-setup"

#: How often the poll loop re-checks the PR and repeats the reminder.
REMINDER_INTERVAL_S = 4 * 60

_RULE = "=" * 72


def reminder_block(url: str, default_branch: str) -> str:
    """The boxed reminder printed while the setup PR is open."""
    return "\n".join(
        [
            _RULE,
            "  ACTION REQUIRED: merge the ScienceHands team setup PR",
            f"    {url}",
            f"  Team management stays inactive until it is on {default_branch}:",
            "  GitHub only runs the team workflow from the default branch.",
            _RULE,
        ]
    )


class TeamSetupReminder:
    """Tracks the open team-setup PR for one repo and says what to do about it.

    ``gh`` is the daemon's ``GitHubClient`` (only ``get`` is used). Lookups are
    best-effort: a failed request is skipped silently and retried on the next
    check, because a reminder is never worth interrupting the daemon for.
    """

    def __init__(
        self,
        gh: Any,
        repo: str,
        *,
        interval_s: float = REMINDER_INTERVAL_S,
        clock: Callable[[], float] = time.time,
        log: Callable[[str], None] = lambda msg: print(msg, flush=True),
    ) -> None:
        self.gh = gh
        self.repo = repo
        self.interval_s = interval_s
        self.clock = clock
        self.log = log
        self._last_check: Optional[float] = None
        self._open_pr: Optional[dict] = None  # the open PR seen at the last check

    def _find_open_pr(self) -> Optional[dict]:
        owner = self.repo.split("/", 1)[0]
        pulls = self.gh.get(
            f"/repos/{self.repo}/pulls",
            params={"head": f"{owner}:{SETUP_BRANCH}", "state": "open", "per_page": 1},
        )
        return pulls[0] if isinstance(pulls, list) and pulls else None

    def check(self) -> None:
        """Look the PR up now and print the reminder or the outcome."""
        self._last_check = self.clock()
        try:
            pr = self._find_open_pr()
        except Exception:  # noqa: BLE001 - best-effort; retried next interval
            return

        if pr is not None:
            self._open_pr = pr
            default_branch = (pr.get("base") or {}).get("ref") or "the default branch"
            self.log(reminder_block(pr.get("html_url", ""), default_branch))
            return

        if self._open_pr is None:
            return  # never saw one open: nothing pending, nothing to report
        previous = self._open_pr
        try:
            merged = bool(self.gh.get(f"/repos/{self.repo}/pulls/{previous['number']}").get("merged"))
        except Exception:  # noqa: BLE001 - best-effort; retried next interval
            return
        self._open_pr = None
        if merged:
            self.log(
                f"[team-setup] setup PR #{previous['number']} merged; "
                "team management is now active."
            )
        else:
            self.log(
                f"[team-setup] setup PR #{previous['number']} was closed without "
                "merging; team management stays inactive. Restart the daemon to "
                "open a new one."
            )

    def maybe_check(self) -> None:
        """``check()`` when the interval has passed since the last one."""
        if self._last_check is None or self.clock() - self._last_check >= self.interval_s:
            self.check()
