from __future__ import annotations

from pathlib import Path

from sciencehands.tools import research_tools as gr


def test_task_intake_missing_research_question_has_list_debug_info() -> None:
    result = gr.task_intake_handler({"repo": "owner/repo"})

    assert result["success"] is False
    assert isinstance(result.get("debug_info"), list)


def test_task_intake_missing_issue_url_has_list_debug_info(monkeypatch) -> None:
    monkeypatch.setattr(gr.config, "exists", lambda: True)
    monkeypatch.setattr(
        gr.config,
        "get",
        lambda key, default=None: (
            "owner/repo" if key == "repo.full" else str(Path.cwd()) if key == "project.root" else default
        ),
    )

    result = gr.task_intake_handler(
        {
            "research_question_or_task": "How does tropical exposure affect series resistance?",
            "domain_knowledge": "Observed field degradation in humid climates.",
        }
    )

    assert result["success"] is False
    assert "No issue_url provided" in result.get("awaiting", {}).get("error", "")
    assert isinstance(result.get("debug_info"), list)


def _configure_task_intake(monkeypatch, tmp_path, branch_info):
    events = []

    monkeypatch.delenv("SCIENCEHANDS_IDENTITY", raising=False)
    monkeypatch.setattr(gr.config, "exists", lambda: True)
    monkeypatch.setattr(
        gr.config,
        "get",
        lambda key, default=None: (
            "owner/repo" if key == "repo.full" else str(tmp_path) if key == "project.root" else default
        ),
    )
    monkeypatch.setattr(
        gr.config, "update", lambda values: events.append(("update", values))
    )
    monkeypatch.setattr(
        gr.config, "load_for_issue", lambda issue_number: events.append(("load", issue_number))
    )
    monkeypatch.setattr(gr.config, "save", lambda issue_number: None)
    monkeypatch.setattr(gr, "ensure_dirs_owned_by_openhands", lambda path: None)
    monkeypatch.setattr(gr, "dedupe_slug", lambda project_root, slug, question: slug)
    monkeypatch.setattr(
        gr,
        "write_text",
        lambda path, content: events.append(("write", Path(path).name)),
    )
    monkeypatch.setattr(
        gr,
        "_ensure_research_branch",
        lambda project_root, branch_name: events.append(("branch", branch_name)) or branch_info,
    )
    return events


def test_task_intake_ensures_branch_before_writing_issue_artifacts(monkeypatch, tmp_path) -> None:
    events = _configure_task_intake(
        monkeypatch,
        tmp_path,
        {"branch": "sciencehands/issue-144-task", "action": "created_new"},
    )

    result = gr.task_intake_handler(
        {
            "research_question_or_task": "How does branch setup affect intake?",
            "issue_url": "https://github.com/owner/repo/issues/144",
        }
    )

    assert result["success"] is True
    assert [event[0] for event in events] == [
        "branch",
        "load",
        "update",
        "write",
        "write",
    ]


def test_task_intake_fails_when_branch_setup_is_skipped(monkeypatch, tmp_path) -> None:
    _configure_task_intake(
        monkeypatch,
        tmp_path,
        {
            "branch": "sciencehands/issue-144-task",
            "action": "skipped",
            "error": "checkout failed",
        },
    )

    result = gr.task_intake_handler(
        {
            "research_question_or_task": "How does branch setup affect intake?",
            "issue_url": "https://github.com/owner/repo/issues/144",
        }
    )

    assert result["success"] is False
    assert "checkout failed" in result["awaiting"]["error"]