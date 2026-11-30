#!/usr/bin/env python3
"""
Unit/integration tests for the human-advisor auto-labeling path in app.py.

`ensure_advisor_label_on_issues` is the opt-in mechanism (gated by
SCIENCEHANDS_HUMAN_ADVISOR_AUTO_LABEL in the daemon loop) that keeps Alex looped
in on every open Issue/PR by applying the advisor label. These tests exercise it
against a mocked GitHubClient — no network — verifying:

  * the label is created once (idempotent across polls via state flag),
  * only open Issues MISSING the label are labeled (no redundant POSTs),
  * a pre-existing label (create returns 422 / already_exists) is tolerated,
  * per-item label failures are swallowed and don't abort the whole sweep,
  * the returned count reflects only the newly-labeled items.

The daemon calls this each loop iteration; a raise here would crash the poller,
so the "errors are swallowed" behavior is a correctness requirement, not a nicety.
"""

from __future__ import annotations

from typing import Any, Dict, List
from unittest.mock import MagicMock

import pytest

from sciencehands.app.app import GitHubClient, ensure_advisor_label_on_issues

REPO = "acme/lab"
LABEL = "alex"


def _mock_gh() -> MagicMock:
    gh = MagicMock(spec=GitHubClient)
    gh.api_base = "https://api.github.com"
    return gh


def _issue(number: int, labels: List[str]) -> Dict[str, Any]:
    return {
        "number": number,
        "labels": [{"name": n} for n in labels],
        "html_url": f"https://github.com/{REPO}/issues/{number}",
    }


def _fresh_state() -> Dict[str, Any]:
    return {"seen": {}, "watermarks": {}}


def test_creates_label_once_and_labels_unlabeled_issues() -> None:
    gh = _mock_gh()
    gh.get.return_value = [
        _issue(1, []),
        _issue(2, ["sciencehands"]),  # missing the advisor label -> gets it
        _issue(3, [LABEL]),           # already labeled -> skipped
    ]
    state = _fresh_state()

    labeled = ensure_advisor_label_on_issues(gh, REPO, LABEL, state)

    assert labeled == 2
    # Label created exactly once (the repo-level /labels endpoint — note the
    # per-issue apply endpoint ALSO ends in /labels, so exclude /issues/ paths).
    label_creates = [
        c for c in gh.post.call_args_list
        if c.args[0] == f"/repos/{REPO}/labels"
    ]
    assert len(label_creates) == 1
    # Applied to issues #1 and #2 only, never #3.
    applied = [
        c.args[0] for c in gh.post.call_args_list if "/issues/" in c.args[0]
    ]
    assert applied == [
        f"/repos/{REPO}/issues/1/labels",
        f"/repos/{REPO}/issues/2/labels",
    ]
    # State records that the label has been ensured (so we don't recreate it).
    assert state["advisor_label_ensured"] is True


def test_label_not_recreated_on_second_call() -> None:
    """The label-create POST happens only on the first call; subsequent polls
    (state flag set) skip creation and just apply to any new unlabeled Issues."""
    gh = _mock_gh()
    gh.get.return_value = [_issue(1, [])]
    state = _fresh_state()

    ensure_advisor_label_on_issues(gh, REPO, LABEL, state)
    gh.reset_mock()
    gh.get.return_value = [_issue(1, [LABEL]), _issue(9, [])]

    labeled = ensure_advisor_label_on_issues(gh, REPO, LABEL, state)

    assert labeled == 1  # only the new unlabeled #9
    # No /labels create on the second call.
    assert not any(c.args[0].endswith("/labels") and "/issues/" not in c.args[0]
                   for c in gh.post.call_args_list)
    applied = [c.args[0] for c in gh.post.call_args_list if "/issues/" in c.args[0]]
    assert applied == [f"/repos/{REPO}/issues/9/labels"]


def test_preexisting_label_create_422_is_tolerated() -> None:
    """A 422 (label already exists) on create must not raise or abort labeling."""
    gh = _mock_gh()
    state = _fresh_state()

    def _post(path: str, payload: Dict[str, Any]) -> Any:
        if path.endswith("/labels") and "/issues/" not in path:
            raise RuntimeError("GitHub API 422: already_exists")
        return {}

    gh.post.side_effect = _post
    gh.get.return_value = [_issue(1, [])]

    labeled = ensure_advisor_label_on_issues(gh, REPO, LABEL, state)

    assert labeled == 1  # #1 still labeled despite the create 422
    assert state["advisor_label_ensured"] is True


def test_per_issue_label_failure_is_swallowed_and_sweep_continues() -> None:
    """If applying the label to one Issue fails, the sweep continues to the next
    and only successful applications are counted — the daemon must not crash."""
    gh = _mock_gh()
    state = _fresh_state()

    def _post(path: str, payload: Dict[str, Any]) -> Any:
        if path == f"/repos/{REPO}/issues/1/labels":
            raise RuntimeError("GitHub API 403: forbidden")
        return {}

    gh.post.side_effect = _post
    gh.get.return_value = [_issue(1, []), _issue(2, [])]

    labeled = ensure_advisor_label_on_issues(gh, REPO, LABEL, state)

    # #1 failed, #2 succeeded -> count is 1, no exception propagated.
    assert labeled == 1


def test_no_open_issues_returns_zero() -> None:
    gh = _mock_gh()
    gh.get.return_value = []
    state = _fresh_state()

    assert ensure_advisor_label_on_issues(gh, REPO, LABEL, state) == 0
    # Label is still ensured even when there are no issues to label.
    assert state["advisor_label_ensured"] is True


def test_get_none_response_is_treated_as_empty() -> None:
    """gh.get returning None (defensive) must not raise (the `or []` guard)."""
    gh = _mock_gh()
    gh.get.return_value = None
    state = _fresh_state()

    assert ensure_advisor_label_on_issues(gh, REPO, LABEL, state) == 0
