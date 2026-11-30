from sciencehands.github import format_issue_thread


def _thread():
    return {
        "issue": {
            "number": 12,
            "title": "Question",
            "user": {"login": "author"},
            "state": "open",
            "body": "Issue body",
            "labels": [],
        },
        "comments": [
            {"user": {"login": "first"}, "created_at": "t1", "body": "First"},
            {"user": {"login": "last"}, "created_at": "t2", "body": "Trigger"},
        ],
    }


def test_format_issue_thread_omits_triggering_last_comment():
    formatted = format_issue_thread(_thread())

    assert "First" in formatted
    assert "Trigger" not in formatted
    assert "Thread (1 comments)" in formatted


def test_format_issue_thread_can_omit_comment_thread():
    formatted = format_issue_thread(_thread(), use_thread=False)

    assert "Issue body" in formatted
    assert "Thread" not in formatted
    assert "First" not in formatted
    assert "Trigger" not in formatted