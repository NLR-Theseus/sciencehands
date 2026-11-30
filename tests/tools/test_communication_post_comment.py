from types import SimpleNamespace

import sciencehands.github as github
import sciencehands.tools.communication as communication


def _configure_post(monkeypatch, status_code, response_text):
    monkeypatch.setattr(communication, "load_github_token", lambda: "token")
    monkeypatch.setattr(communication, "_get_call_cost_footer", lambda: "")
    monkeypatch.setattr(
        github.requests,
        "post",
        lambda *args, **kwargs: SimpleNamespace(
            status_code=status_code, text=response_text
        ),
    )


def test_post_issue_comment_reports_http_failure(monkeypatch):
    _configure_post(monkeypatch, 401, '{"message": "Bad credentials"}')

    result = communication.post_issue_PR_comment(
        {
            "issue_PR_url": "https://github.com/owner/repo/issues/123",
            "comment": "Progress update",
        }
    )

    assert result["success"] is False
    assert result["blocked"] is True
    assert result["awaiting"]["failed_step"] == "post_issue_PR_comment"
    assert "401" in result["awaiting"]["error"]
    assert "Bad credentials" in result["awaiting"]["error"]


def test_post_issue_comment_reports_success_for_created_comment(monkeypatch):
    _configure_post(monkeypatch, 201, "")

    result = communication.post_issue_PR_comment(
        {
            "issue_PR_url": "https://github.com/owner/repo/issues/123",
            "comment": "Progress update",
        }
    )

    assert result["success"] is True
    assert result["blocked"] is False
