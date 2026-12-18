#!/usr/bin/env python3
"""Back up and replace a ScienceHands team discussion without deleting history.

Stop the coadvisor daemon and running agents, disable the team renderer workflow,
and pause other discussion writers before starting. Use an authenticated `gh`
with Discussions write and Contents write permissions, including permission to
push directly to the default branch. By default, the coadvisor state file is
read from the standard per-repository location under --run-root. Use --state
when the daemon uses a different path (via its --state option or STATE_PATH):

```bash
python3 scripts/rollover_team_discussion.py \
  https://github.com/OWNER/REPO/discussions/123 \
  --run-root /path/to/run-root \
  --confirm-paused
```

python3 scripts/rollover_team_discussion.py \
  https://github.com/NLR-Theseus/sciencehands-analysis/discussions/314 \
  --run-root /mnt/data/theseus/.sciencehands/.sciencehands-analysis \
  --confirm-paused

The script holds the state file's daemon owner lock and saves private backups
and a rollover journal in the run root. If interrupted or a GitHub operation
fails, keep writers stopped and rerun the same command to continue. Changes
already made on GitHub are not automatically rolled back; inspect the error
before retrying. The script refuses conflicting titles, state or changed old
comments. GitHub operations are not atomic, so other writers must remain paused.

After it succeeds, manually unpin the old discussion and pin the replacement.
Restart the hard-stopped agents and daemon; agents clone the default branch
on restart. Then re-enable the renderer workflow. Old links continue to point
to the old discussion; the new discussion has a different URL. Existing replies
stay only on the old thread and in the backup.

### Archiving comments in place

Use the authenticated `gh` CLI and
[`scripts/archive_team_discussion.py`](scripts/archive_team_discussion.py) to
download the discussion body and every comment/reply as a timestamped JSON file
in an existing ScienceHands run root:

```bash
python3 scripts/archive_team_discussion.py \
  https://github.com/OWNER/REPO/discussions/123 \
  --run-root /path/to/run-root
```

Pause ScienceHands and other discussion writers, then add `--delete` to take a
fresh backup and **irreversibly delete** all comments and replies except the
top-level cost tracker and heartbeat anchor. Replies under those two anchors
are deleted too. The anchors are identified by ScienceHands' body markers,
not GitHub pin status; both must be uniquely present. The discussion itself is
not deleted or unpinned.

Deletion starts only after the backup has been flushed to disk and read back.
The script stops on API errors, missing delete permissions, or detected changes;
a partial deletion is possible, and its original backup is retained. Pause
writers because GitHub cannot make backup/deletion atomic. Backups contain
comment text, authors, timestamps, IDs, URLs, and basic moderation metadata;
attachments are links only, not downloaded files. Keep these private JSON
backups safe. No reactions or edit history are archived.

"""

from __future__ import annotations

import argparse
import base64
import json
from pathlib import Path
import re
import subprocess
import sys
import uuid
from typing import Any
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sciencehands import paths
from sciencehands.app import file_state
from scripts import archive_team_discussion as archive


TITLE = "Team Roster and Discussion"
STATE_FILE = ".github/team-discussion.json"


def api(method: str, endpoint: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    args = ["gh", "api", "--hostname", "github.com", "--method", method, endpoint]
    if payload is not None:
        args.extend(["--input", "-"])
    result = subprocess.run(
        args, input=json.dumps(payload) if payload is not None else None,
        text=True, capture_output=True, check=True,
    )
    return json.loads(result.stdout)


def repository(owner: str, repo: str, number: int) -> dict[str, Any]:
    data = archive.graphql(
        """
        query($owner: String!, $repo: String!, $number: Int!) {
          repository(owner: $owner, name: $repo) {
            id defaultBranchRef { name }
            discussion(number: $number) {
              id number url title body category { id }
              viewerCanUpdate
            }
          }
        }
        """,
        owner=owner, repo=repo, number=number,
    )
    result = data["repository"]
    if not result or not result["discussion"] or not result["defaultBranchRef"]:
        raise RuntimeError("Repository, default branch, or discussion is not accessible")
    return result


def find_titles(owner: str, repo: str, titles: set[str]) -> list[dict[str, Any]]:
    after = None
    cursors: set[str] = set()
    found = []
    while True:
        data = archive.graphql(
            """
            query($owner: String!, $repo: String!, $after: String) {
              repository(owner: $owner, name: $repo) {
                discussions(first: 100, after: $after) {
                  nodes { id number url title body }
                  pageInfo { hasNextPage endCursor }
                }
              }
            }
            """,
            owner=owner, repo=repo, after=after,
        )
        connection = data["repository"]["discussions"]
        found.extend(node for node in connection["nodes"] if node["title"] in titles)
        page = connection["pageInfo"]
        if not page["hasNextPage"]:
            return found
        after = page["endCursor"]
        if not after or after in cursors:
            raise RuntimeError("Invalid discussion pagination cursor")
        cursors.add(after)


def renderer_state(owner: str, repo: str, branch: str) -> tuple[dict[str, Any], str]:
    result = api(
        "GET", f"repos/{owner}/{repo}/contents/{STATE_FILE}?ref={quote(branch, safe='')}",
    )
    if result.get("encoding") != "base64" or not result.get("sha"):
        raise RuntimeError("Could not read the renderer state file and its SHA")
    state = json.loads(base64.b64decode(result["content"]).decode("utf-8"))
    if not isinstance(state, dict):
        raise RuntimeError("Renderer state is not a JSON object")
    return state, result["sha"]


def update_renderer(
    owner: str, repo: str, branch: str, old_id: str, new: dict[str, Any],
) -> None:
    state, sha = renderer_state(owner, repo, branch)
    if state.get("id") not in (old_id, new["id"]):
        raise RuntimeError("Renderer state points to an unexpected discussion")
    expected = {"id": new["id"], "number": new["number"], "url": new["url"]}
    if any(state.get(key) != value for key, value in expected.items()):
        state.update(expected)
        content = base64.b64encode(
            (json.dumps(state, indent=2) + "\n").encode("utf-8")
        ).decode("ascii")
        api("PUT", f"repos/{owner}/{repo}/contents/{STATE_FILE}", {
            "message": f"chore: roll over team discussion #{new['number']}",
            "content": content,
            "sha": sha,
            "branch": branch,
        })
    actual, _ = renderer_state(owner, repo, branch)
    if any(actual.get(key) != value for key, value in expected.items()):
        raise RuntimeError("Renderer state verification failed")


def create_discussion(repo_id: str, category_id: str, title: str, body: str) -> dict[str, Any]:
    data = archive.graphql(
        """
        mutation($repo: ID!, $category: ID!, $title: String!, $body: String!) {
          createDiscussion(input: {repositoryId: $repo, categoryId: $category,
                                   title: $title, body: $body}) {
            discussion { id number url }
          }
        }
        """,
        repo=repo_id, category=category_id, title=title, body=body,
    )
    return data["createDiscussion"]["discussion"]


def set_title(discussion_id: str, title: str) -> None:
    data = archive.graphql(
        """
        mutation($id: ID!, $title: String!) {
          updateDiscussion(input: {discussionId: $id, title: $title}) {
            discussion { id title }
          }
        }
        """,
        id=discussion_id, title=title,
    )
    result = data["updateDiscussion"]["discussion"]
    if result["id"] != discussion_id or result["title"] != title:
        raise RuntimeError("Discussion title update was not confirmed")


def ensure_anchors(discussion_id: str, old: dict[str, Any]) -> dict[str, str]:
    old_cost, old_heartbeat = archive.find_anchors(old)
    bodies = {
        "cost": old_cost["body"],
        "heartbeat": old_heartbeat["body"],
    }
    ids = {}
    for kind, body in bodies.items():
        comments = archive.fetch_connection(discussion_id, "comments")
        matches = [
            c for c in comments
            if (c["body"].startswith(archive.COST_MARKER) if kind == "cost"
                else archive.HEARTBEAT_MARKER in c["body"])
        ]
        if len(matches) > 1 or (matches and matches[0]["body"] != body):
            raise RuntimeError(f"Replacement has an ambiguous or changed {kind} anchor")
        if not matches:
            archive.graphql(
                """
                mutation($id: ID!, $body: String!) {
                  addDiscussionComment(input: {discussionId: $id, body: $body}) {
                    comment { id }
                  }
                }
                """,
                id=discussion_id, body=body,
            )
            comments = archive.fetch_connection(discussion_id, "comments")
            matches = [c for c in comments if c["body"] == body]
        if len(matches) != 1:
            raise RuntimeError(f"Could not verify replacement {kind} anchor")
        ids[kind] = matches[0]["id"]
    if ids["cost"] == ids["heartbeat"]:
        raise RuntimeError("Replacement anchors are not distinct")
    return ids


def read_daemon_state(path: Path, repo: str, discussion_ids: set, cost_ids: set) -> dict[str, Any]:
    state = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(state, dict) or state.get("repo") not in (None, repo):
        raise RuntimeError("Daemon state does not belong to this repository")
    if state.get("daemon_role") not in (None, "coadvisor"):
        raise RuntimeError("Daemon state does not belong to the coadvisor")
    if state.get("team_discussion_id") not in discussion_ids:
        raise RuntimeError("Daemon state points to an unexpected discussion")
    if state.get("cost_tracker_comment_id") not in cost_ids:
        raise RuntimeError("Daemon state points to an unexpected cost tracker")
    return state


def update_daemon_state(path: Path, repo: str, old_id: str, old_cost: str,
                        new: dict[str, Any], new_cost: str) -> None:
    state = read_daemon_state(path, repo, {None, old_id, new["id"]}, {None, old_cost, new_cost})
    state.update({
        "team_discussion_id": new["id"],
        "team_discussion_number": new["number"],
        "team_discussion_checked_at": None,
        "cost_tracker_comment_id": new_cost,
    })
    file_state.atomic_write(path, state)
    if json.loads(path.read_text(encoding="utf-8")) != state:
        raise RuntimeError("Daemon state verification failed")


def rollover(owner: str, repo: str, number: int, root: Path, state_path: Path) -> None:
    slug = f"{owner}/{repo}"
    journal_path = root / f"discussion-rollover-{owner}-{repo}-{number}.json"
    remote = repository(owner, repo, number)
    old_remote = remote["discussion"]
    branch = remote["defaultBranchRef"]["name"]
    if not old_remote["viewerCanUpdate"]:
        raise RuntimeError("No permission to update the old discussion")

    if journal_path.exists():
        journal = json.loads(journal_path.read_text(encoding="utf-8"))
        if (journal["old_id"] != old_remote["id"]
                or journal["state_path"] != str(state_path.resolve())
                or journal["branch"] != branch):
            raise RuntimeError(f"Rollover journal does not match this run: {journal_path}")
        old = json.loads(Path(journal["backup"]).read_text(encoding="utf-8"))["discussion"]
        if old["id"] != old_remote["id"]:
            raise RuntimeError("Rollover backup refers to a different discussion")
    else:
        if old_remote["title"] != TITLE:
            raise RuntimeError(f"Old discussion must have the title {TITLE!r}")
        renderer, _ = renderer_state(owner, repo, branch)
        if renderer.get("id") != old_remote["id"]:
            raise RuntimeError("Renderer state does not point to the old discussion")
        old = archive.snapshot(owner, repo, number)
        old_cost = archive.find_anchors(old)[0]["id"]
        state = read_daemon_state(state_path, slug, {None, old_remote["id"]}, {None, old_cost})
        if archive.snapshot(owner, repo, number) != old:
            raise RuntimeError("Old discussion changed during backup; pause writers and retry")
        backup = archive.write_backup(old, root, owner, repo)
        state_backup = root / f"discussion-rollover-{owner}-{repo}-{number}-daemon-state.json"
        if state_backup.exists():
            if json.loads(state_backup.read_text(encoding="utf-8")) != state:
                raise RuntimeError(f"Existing daemon state backup differs: {state_backup}")
        else:
            file_state.atomic_write(state_backup, state, mode=0o600)
        if json.loads(state_backup.read_text(encoding="utf-8")) != state:
            raise RuntimeError("Daemon state backup verification failed")
        journal = {
            "old_id": old_remote["id"], "backup": str(backup.resolve()),
            "state_path": str(state_path.resolve()), "state_backup": str(state_backup.resolve()),
            "branch": branch, "operation": uuid.uuid4().hex,
        }
        file_state.atomic_write(journal_path, journal, mode=0o600)
        print(f"Backups: {backup} and {state_backup}", flush=True)

    if journal.get("complete"):
        print(f"Rollover already completed: {journal['new']['url']}")
        print(f"Manually unpin {old_remote['url']} and pin {journal['new']['url']}.")
        print("Restart the hard-stopped agents and daemon to clone the default branch, then re-enable the renderer.")
        return

    operation = journal["operation"]
    marker = f"<!-- sciencehands:rollover:{operation} -->"
    pending_title = f"{TITLE} (rollover {operation})"
    archived_title = f"{TITLE} (archived #{number})"
    matches = find_titles(owner, repo, {TITLE, pending_title, archived_title})
    new = journal.get("new")
    allowed_ids = {old_remote["id"]}
    if new:
        allowed_ids.add(new["id"])
    if any(d["id"] not in allowed_ids and d["title"] == TITLE for d in matches):
        raise RuntimeError("Another discussion has the team title; resolve it before retrying")
    old_cost = archive.find_anchors(old)[0]["id"]
    state = json.loads(state_path.read_text(encoding="utf-8"))
    valid_costs = {None, old_cost}
    if new and state.get("team_discussion_id") == new["id"]:
        cost_comments = [
            c for c in archive.fetch_connection(new["id"], "comments")
            if c["body"].startswith(archive.COST_MARKER)
        ]
        if len(cost_comments) != 1:
            raise RuntimeError("Cannot verify replacement cost tracker in daemon state")
        valid_costs.add(cost_comments[0]["id"])
    read_daemon_state(state_path, slug, {None, *allowed_ids}, valid_costs)
    renderer, _ = renderer_state(owner, repo, branch)
    if renderer.get("id") not in allowed_ids:
        raise RuntimeError("Renderer state points to an unexpected discussion")
    if not new:
        candidates = [d for d in matches if d["title"] == pending_title and marker in d["body"]]
        if len(candidates) > 1:
            raise RuntimeError("Multiple pending replacement discussions found")
        if candidates:
            new = {key: candidates[0][key] for key in ("id", "number", "url")}
        else:
            new = create_discussion(
                remote["id"], old_remote["category"]["id"], pending_title,
                old["body"] + "\n\n" + marker,
            )
        journal["new"] = new
        file_state.atomic_write(journal_path, journal, mode=0o600)
        print(f"Replacement created: {new['url']}", flush=True)

    current_old = archive.snapshot(owner, repo, number)
    if current_old["body"] != old["body"] or current_old["comments"] != old["comments"]:
        raise RuntimeError("Old discussion changed after backup; pause writers and investigate")
    anchors = ensure_anchors(new["id"], old)
    if old_remote["title"] == TITLE:
        set_title(old_remote["id"], archived_title)
    elif old_remote["title"] != archived_title:
        raise RuntimeError("Old discussion title changed unexpectedly")
    new_remote = repository(owner, repo, new["number"])["discussion"]
    if new_remote["id"] != new["id"]:
        raise RuntimeError("Replacement discussion ID changed unexpectedly")
    if new_remote["title"] == pending_title:
        set_title(new["id"], TITLE)
    elif new_remote["title"] != TITLE:
        raise RuntimeError("Replacement discussion title changed unexpectedly")
    update_renderer(owner, repo, branch, old_remote["id"], new)
    update_daemon_state(state_path, slug, old_remote["id"], old_cost, new, anchors["cost"])
    final = find_titles(owner, repo, {TITLE, archived_title})
    if ({d["id"] for d in final if d["title"] == TITLE} != {new["id"]}
            or not any(d["id"] == old_remote["id"] and d["title"] == archived_title for d in final)):
        raise RuntimeError("Discussion title verification failed")
    ensure_anchors(new["id"], old)
    final_renderer, _ = renderer_state(owner, repo, branch)
    if any(final_renderer.get(key) != new[key] for key in ("id", "number", "url")):
        raise RuntimeError("Renderer state changed during rollover")
    journal["complete"] = True
    file_state.atomic_write(journal_path, journal, mode=0o600)
    print(f"Rollover verified: {new['url']}")
    print(f"Manually unpin {old_remote['url']} and pin {new['url']}.")
    print("Restart the hard-stopped agents and daemon to clone the default branch, then re-enable the renderer.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("discussion_url", help="https://github.com/OWNER/REPO/discussions/N")
    parser.add_argument("--run-root", required=True, type=Path, help="Existing backup directory")
    parser.add_argument(
        "--state", type=Path,
        help="Coadvisor daemon state JSON (default: per-repository state under --run-root)",
    )
    parser.add_argument(
        "--confirm-paused", action="store_true",
        help="Confirm daemon, agents, renderer workflow and other discussion writers are stopped",
    )
    args = parser.parse_args(argv)
    match = re.fullmatch(
        r"https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/discussions/([1-9][0-9]*)/?",
        args.discussion_url,
    )
    if not match:
        parser.error("Expected https://github.com/OWNER/REPO/discussions/N")
    if not args.confirm_paused:
        parser.error("Stop all writers and pass --confirm-paused")
    try:
        owner, repo, number = match.groups()
        state_path = args.state or paths.daemon_state_path(
            environ={"SCIENCEHANDS_RUN_ROOT": str(args.run_root)},
            repo=f"{owner}/{repo}",
            role="coadvisor",
        )
        if not args.run_root.is_dir():
            raise ValueError(f"Run root must be an existing directory: {args.run_root}")
        if not state_path.is_file():
            raise ValueError(
                f"Daemon state file does not exist: {state_path}. "
                "Use --state if the daemon uses a different path."
            )
        with file_state.lock(Path(str(state_path) + ".owner.lock"), blocking=False):
            rollover(owner, repo, int(number), args.run_root.resolve(), state_path.resolve())
        return 0
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.CalledProcessError) as exc:
        detail = exc.stderr if isinstance(exc, subprocess.CalledProcessError) else str(exc)
        print(f"error: {detail}\nKeep writers paused; resolve the error and rerun the same command.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
