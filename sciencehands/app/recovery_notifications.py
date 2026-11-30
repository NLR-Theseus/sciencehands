"""Daemon-side replies for user mentions a Co-Advisor could not process."""

from __future__ import annotations

import hashlib
import json
import logging
import time
from pathlib import Path
from typing import Any, Protocol

from requests.exceptions import RequestException

from sciencehands.app.conversation_health import write_json
from sciencehands.app.data_models import Trigger
from sciencehands.app.session_manager import trigger_to_dict

logger = logging.getLogger(__name__)
DIRECTORY = "recovery_notifications"
#: Hidden prefix on automated notices that are not answers (rate limit, access).
#: Recovery answer detection ignores comments carrying it, so a notice posted in
#: a thread while an admitted request is running can't pass for that request's reply.
NOTICE_MARKER_PREFIX = "<!-- sciencehands:notice:"


def notice_marker(kind: str) -> str:
    return f"{NOTICE_MARKER_PREFIX}{kind} -->"


class GitHubReplies(Protocol):
    def get(self, path: str, params: dict[str, Any] | None = None) -> Any: ...
    def post(self, path: str, payload: dict[str, Any]) -> Any: ...
    def graphql(self, query: str, variables: dict[str, Any] | None = None) -> Any: ...


def track_trigger(workspace: Path, trigger: Trigger) -> Path | None:
    mention = (
        trigger.kind in {"mention_comment", "discussion_comment"}
        or (
            trigger.kind in {"issue_created", "pr_created"}
            and trigger.is_user_mention
        )
    )
    if not mention or not trigger.actor:
        return None
    surface = "review_comment" if trigger.review_comment_id else trigger.kind
    digest = hashlib.sha256(f"{trigger.repo}:{surface}:{trigger.key}".encode()).hexdigest()
    directory = workspace / DIRECTORY
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{digest}.json"
    if not path.exists():
        write_json(path, {
            "trigger": trigger_to_dict(trigger), "state": "queued",
            "created_at": time.time(),
        })
    return path


def complete_trigger(
    path: Path, *, conversation_id: str, status: str, progress: bool | None, detail: str,
) -> None:
    record = json.loads(path.read_text())
    if record["state"] in {"sent", "answered"}:
        return
    record.update(
        state="ready", conversation_id=conversation_id,
        execution_status=status, progress=progress, detail=detail,
    )
    write_json(path, record)


def start_trigger(path: Path) -> None:
    record = json.loads(path.read_text())
    if record["state"] not in {"sent", "answered"}:
        record.update(state="running", started_at=time.time())
        write_json(path, record)


def _comments(gh: GitHubReplies, trigger: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    repo, number = trigger["repo"], trigger["number"]
    if trigger["kind"] == "discussion_comment":
        parent = trigger["discussion_comment_id"]
        comments: list[dict[str, Any]] = []
        cursor = None
        while True:
            data = gh.graphql("""
                query($id:ID!,$cursor:String){
                  node(id:$id){... on DiscussionComment{
                    discussion{id}
                    replies(first:100,after:$cursor){
                      nodes{body createdAt author{login}}
                      pageInfo{hasNextPage endCursor}
                    }
                  }}
                }""", {"id": parent, "cursor": cursor})
            node = data["node"]
            if not node:
                raise RuntimeError("Recovery reply target is unavailable")
            replies = node["replies"]
            comments.extend(replies["nodes"])
            if not replies["pageInfo"]["hasNextPage"]:
                return comments, node["discussion"]["id"]
            cursor = replies["pageInfo"]["endCursor"]
    review_id = trigger.get("review_comment_id")
    endpoint = (
        f"/repos/{repo}/pulls/{number}/comments" if review_id
        else f"/repos/{repo}/issues/{number}/comments"
    )
    comments = []
    page = 1
    while True:
        batch = gh.get(endpoint, params={"per_page": 100, "page": page})
        if review_id:
            comments.extend(c for c in batch if c.get("in_reply_to_id") == review_id)
        else:
            comments.extend(batch)
        if len(batch) < 100:
            return comments, ""
        page += 1


def post_reply(
    gh: GitHubReplies, trigger: dict[str, Any], body: str, *, discussion_id: str = "",
) -> Any:
    """Reply where ``trigger`` was posted; return the new comment's id.

    A discussion reply needs the discussion's node id; pass it when the caller
    already has it, or it is looked up from the comment being answered.
    """
    if trigger["kind"] == "discussion_comment":
        parent = trigger["discussion_comment_id"]
        if not discussion_id:
            node = gh.graphql(
                "query($id:ID!){node(id:$id){... on DiscussionComment{discussion{id}}}}",
                {"id": parent},
            )["node"]
            if not node:
                raise RuntimeError("Reply target is unavailable")
            discussion_id = node["discussion"]["id"]
        result = gh.graphql("""
            mutation($id:ID!,$parent:ID!,$body:String!){
              addDiscussionComment(input:{
                discussionId:$id,replyToId:$parent,body:$body
              }){comment{id}}
            }""", {"id": discussion_id, "parent": parent, "body": body})
        return result["addDiscussionComment"]["comment"]["id"]
    if trigger.get("review_comment_id"):
        result = gh.post(
            f"/repos/{trigger['repo']}/pulls/{trigger['number']}/comments/"
            f"{trigger['review_comment_id']}/replies", {"body": body},
        )
    else:
        result = gh.post(
            f"/repos/{trigger['repo']}/issues/{trigger['number']}/comments", {"body": body},
        )
    return result["id"]


def notify_pending(workspace: Path, gh: GitHubReplies, self_login: str) -> int:
    """Retry failed posts; remote markers also cover a lost POST acknowledgement."""
    from datetime import datetime

    sent = 0
    for path in sorted((workspace / DIRECTORY).glob("*.json")):
        try:
            record = json.loads(path.read_text())
            if record["state"] in {"queued", "running"}:
                status_path = workspace / "status.json"
                if status_path.exists():
                    runner = json.loads(status_path.read_text())
                    if runner.get("status") == "crashed" and runner.get("ts", 0) >= record["created_at"]:
                        complete_trigger(
                            path, conversation_id="", status="error", progress=False,
                            detail=str(runner.get("detail", "")),
                        )
                        record = json.loads(path.read_text())
            if record["state"] != "ready":
                continue
            status = record["execution_status"]
            if status not in {"error", "stuck", "unknown", "finished", "idle"}:
                continue
            if status not in {"error", "stuck"} and record["progress"] is None:
                continue
            if status not in {"error", "stuck"} and record["progress"]:
                record["state"] = "answered"
                write_json(path, record)
                continue
            trigger = record["trigger"]
            if trigger.get("actor", "").lower() == self_login.lower():
                record["state"] = "answered"
                write_json(path, record)
                continue
            if trigger.get("number") is None:
                raise ValueError("Recovery trigger has no reply destination")
            marker = f"<!-- sciencehands:recovery:{path.stem} -->"
            comments, discussion_id = _comments(gh, trigger)
            already_sent = False
            answered = False
            for comment in comments:
                author = (comment.get("author") or comment.get("user") or {}).get("login", "")
                if author.lower() != self_login.lower():
                    continue
                body = comment.get("body") or ""
                if marker in body:
                    already_sent = True
                    break
                created = comment.get("createdAt") or comment.get("created_at")
                automated = "sciencehands:recovery:" in body or NOTICE_MARKER_PREFIX in body
                if created and not automated:
                    timestamp = datetime.fromisoformat(created.replace("Z", "+00:00")).timestamp()
                    answered |= timestamp >= int(record.get("started_at", record["created_at"]))
            if already_sent or answered:
                record["state"] = "sent" if already_sent else "answered"
                write_json(path, record)
                continue
            body = (
                "**ScienceHands: recovery needed.** I couldn't complete this request: "
                "the Co-Advisor conversation reported an error or ended without "
                "observable progress. This is an automated notice, not an agent reply.\n\n"
                "A maintainer should check the conversation status and LLM service, "
                "then follow the documented stop / reset-conversation / resume "
                "recovery procedure. After recovery, please submit your request again; "
                "it has not been automatically retried.\n\n" + marker
            )
            posted_id = post_reply(gh, trigger, body, discussion_id=discussion_id)
            if not posted_id:
                raise RuntimeError("GitHub did not confirm a recovery comment ID")
            record["state"] = "sent"
            write_json(path, record)
            sent += 1
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, RequestException) as exc:
            logger.exception("Recovery notification %s failed; will retry: %s", path, exc)
    return sent
