#!/usr/bin/env python3
"""Back up a team discussion, optionally removing all but its two anchors.

Requires an authenticated gh CLI with discussion read/delete permissions.
Pause ScienceHands and other writers before using --delete; GitHub does not
provide an atomic snapshot-and-delete operation. Attachments remain remote URLs.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any


# Match the markers used by app/cost_tracker.py and tools/team_management.py
# without importing the daemon's dependencies into this standalone script.
COST_MARKER = "### \U0001f4b0 ScienceHands cost tracker"
HEARTBEAT_MARKER = "<!-- sciencehands:heartbeat-anchor -->"
COMMENT_FIELDS = """
    id url body createdAt updatedAt author { login }
    isAnswer isMinimized minimizedReason viewerCanDelete
"""
PAGE_INFO = "pageInfo { hasNextPage endCursor }"


def graphql(query: str, **variables: Any) -> dict[str, Any]:
    result = subprocess.run(
        ["gh", "api", "graphql", "--input", "-"],
        input=json.dumps({"query": query, "variables": variables}),
        text=True,
        capture_output=True,
        check=True,
    )
    response = json.loads(result.stdout)
    if response.get("errors"):
        raise RuntimeError(f"GitHub GraphQL errors: {response['errors']}")
    return response["data"]


def fetch_connection(node_id: str, field: str) -> list[dict[str, Any]]:
    node_type = "Discussion" if field == "comments" else "DiscussionComment"
    query = f"""
        query($id: ID!, $after: String) {{
          node(id: $id) {{
            ... on {node_type} {{
              {field}(first: 100, after: $after) {{
                nodes {{ {COMMENT_FIELDS} }}
                {PAGE_INFO}
              }}
            }}
          }}
        }}
    """
    nodes: list[dict[str, Any]] = []
    after = None
    cursors: set[str] = set()
    while True:
        connection = graphql(query, id=node_id, after=after)["node"][field]
        nodes.extend(connection["nodes"])
        page = connection["pageInfo"]
        if not page["hasNextPage"]:
            return nodes
        after = page["endCursor"]
        if not after or after in cursors:
            raise RuntimeError(f"Invalid pagination cursor for {field}")
        cursors.add(after)


def snapshot(owner: str, repo: str, number: int) -> dict[str, Any]:
    discussion = graphql(
        """
        query($owner: String!, $repo: String!, $number: Int!) {
          repository(owner: $owner, name: $repo) {
            discussion(number: $number) {
              id number url title body createdAt updatedAt author { login }
            }
          }
        }
        """,
        owner=owner, repo=repo, number=number,
    )["repository"]["discussion"]
    if discussion is None:
        raise RuntimeError("Discussion not found or not accessible")
    discussion["comments"] = fetch_connection(discussion["id"], "comments")
    for comment in discussion["comments"]:
        comment["replies"] = fetch_connection(comment["id"], "replies")
    return discussion


def find_anchors(discussion: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    comments = discussion["comments"]
    cost = [c for c in comments if c["body"].startswith(COST_MARKER)]
    heartbeat = [c for c in comments if HEARTBEAT_MARKER in c["body"]]
    if len(cost) != 1 or len(heartbeat) != 1 or cost[0]["id"] == heartbeat[0]["id"]:
        raise RuntimeError(
            "Expected exactly one cost-tracker and one distinct heartbeat anchor."
        )
    return cost[0], heartbeat[0]


def deletion_plan(discussion: dict[str, Any]) -> list[dict[str, Any]]:
    comments = discussion["comments"]
    cost, heartbeat = find_anchors(discussion)
    preserved = {cost["id"], heartbeat["id"]}
    # Delete replies explicitly, including those beneath the preserved anchors.
    return (
        [reply for c in comments for reply in c["replies"]]
        + [c for c in comments if c["id"] not in preserved]
    )


def write_backup(
    discussion: dict[str, Any], run_root: Path, owner: str, repo: str
) -> Path:
    if not run_root.is_dir():
        raise ValueError(f"Run root must be an existing directory: {run_root}")
    timestamp = datetime.now(timezone.utc)
    prefix = (
        f"discussion-archive-{owner}-{repo}-{discussion['number']}-"
        f"{timestamp.strftime('%Y%m%dT%H%M%SZ')}-"
    )
    fd, filename = tempfile.mkstemp(prefix=prefix, suffix=".json", dir=run_root)
    path = Path(filename)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(
            {
                "schema_version": 1,
                "archived_at": timestamp.isoformat(),
                "discussion": discussion,
            },
            stream,
            ensure_ascii=False,
            indent=2,
        )
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    directory_fd = os.open(run_root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
    with path.open(encoding="utf-8") as stream:
        if json.load(stream)["discussion"] != discussion:
            raise RuntimeError(f"Backup verification failed: {path}")
    return path


def delete_comment(comment: dict[str, Any]) -> None:
    current = graphql(
        """
        query($id: ID!) {
          node(id: $id) {
            ... on DiscussionComment {
              id body updatedAt viewerCanDelete replies { totalCount }
            }
          }
        }
        """,
        id=comment["id"],
    )["node"]
    if (
        current is None
        or current["body"] != comment["body"]
        or current["updatedAt"] != comment["updatedAt"]
        or not current["viewerCanDelete"]
        or current["replies"]["totalCount"] != 0
    ):
        raise RuntimeError(
            f"Comment changed, has replies, or cannot be deleted: {comment['url']}. "
            "Stopping; take a fresh backup before retrying."
        )
    result = graphql(
        """
        mutation($id: ID!, $clientMutationId: String!) {
          deleteDiscussionComment(input: {id: $id, clientMutationId: $clientMutationId}) {
            clientMutationId
          }
        }
        """,
        id=comment["id"],
        clientMutationId=comment["id"],
    )
    if (result.get("deleteDiscussionComment") or {}).get("clientMutationId") != comment["id"]:
        raise RuntimeError(f"GitHub did not confirm deletion: {comment['url']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("discussion_url", help="https://github.com/OWNER/REPO/discussions/N")
    parser.add_argument("--run-root", required=True, type=Path, help="Existing SH run root")
    parser.add_argument("--delete", action="store_true", help="Delete after backing up (irreversible)")
    args = parser.parse_args(argv)
    match = re.fullmatch(
        r"https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/discussions/([1-9][0-9]*)/?",
        args.discussion_url,
    )
    if not match:
        parser.error("Expected https://github.com/OWNER/REPO/discussions/N")
    owner, repo, number_text = match.groups()
    number = int(number_text)
    try:
        if not args.run_root.is_dir():
            raise ValueError(f"Run root must be an existing directory: {args.run_root}")
        discussion = snapshot(owner, repo, number)
        backup = write_backup(discussion, args.run_root, owner, repo)
        print(f"Backup saved and verified: {backup}", flush=True)
        plan = deletion_plan(discussion)
        total = sum(1 + len(c["replies"]) for c in discussion["comments"])
        print(f"Archived {total} comments/replies; keeping two anchors; removing {len(plan)}.")
        if not args.delete:
            print("Backup only. Re-run with --delete to back up again and remove comments.")
            return 0
        if any(not c["viewerCanDelete"] for c in plan):
            raise RuntimeError("Missing permission to delete one or more comments; nothing deleted")
        if snapshot(owner, repo, number) != discussion:
            raise RuntimeError("Discussion changed during backup; nothing deleted. Pause writers and retry.")
        for comment in plan:
            delete_comment(comment)
            print(f"Deleted {comment['url']}", flush=True)
        remaining = snapshot(owner, repo, number)
        expected_ids = {c["id"] for c in discussion["comments"]} - {c["id"] for c in plan}
        if (
            {c["id"] for c in remaining["comments"]} != expected_ids
            or any(c["replies"] for c in remaining["comments"])
        ):
            raise RuntimeError("Final verification failed; discussion changed. Keep writers paused and retry.")
        print("Verified: only the cost tracker and heartbeat anchors remain.")
        return 0
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.CalledProcessError) as exc:
        detail = exc.stderr if isinstance(exc, subprocess.CalledProcessError) else str(exc)
        print(f"error: {detail}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
