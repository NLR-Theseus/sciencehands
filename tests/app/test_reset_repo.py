"""Tests for `sciencehands reset-repo`.

The command is irreversible, so the tests that matter most are the ones proving
it does *nothing* unless explicitly confirmed, and that it degrades honestly when
the token lacks repo admin.

Hermetic: the `gh` CLI, git, and the scaffold installer are all stubbed — nothing
here can touch a real repository.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from sciencehands import cli
from sciencehands.app import control, reset_repo as rr
# Captured at import time, before the autouse fake_docker fixture replaces it, so
# the "docker is unreachable" test can exercise the real subprocess path.
from sciencehands.app.session_manager import _docker_out as _real_docker_out

REPO = "o/r"


def _proc(stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess(args=["gh"], returncode=returncode,
                                       stdout=stdout, stderr=stderr)


class FakeGh:
    """Records every `gh` invocation and replies from a canned routing table."""

    def __init__(self, **overrides):
        self.calls = []
        self.overrides = overrides

    def __call__(self, args, cwd=None, timeout=30, env=None):
        self.calls.append(list(args))
        joined = " ".join(args)
        for pattern, response in self.overrides.items():
            if pattern in joined:
                return response(args) if callable(response) else response
        if "/branches/" in joined:
            return _proc(json.dumps({"protected": False}))
        if "/actions/runs" in joined:  # GitHub's shape for a repo with no runs
            return _proc(json.dumps({"total_count": 0, "workflow_runs": []}))
        if "--json" in joined or "graphql" in joined or args[:1] == ["api"]:
            return _proc(json.dumps([]))
        return _proc()

    def ran(self, *fragments):
        return [c for c in self.calls if all(f in " ".join(c) for f in fragments)]


@pytest.fixture
def fake_gh(monkeypatch):
    def _install(**overrides):
        f = FakeGh(**overrides)
        monkeypatch.setattr(rr, "gh", f)
        monkeypatch.setattr(rr, "resolve_github_token_from_host", lambda repo: ("ghs_test", "test"))
        # reset_repo() reads the resolved token back out of the environment, so
        # `gh` subprocesses and the git auth URL see the same credential.
        monkeypatch.setenv("GH_TOKEN", "ghs_test")
        monkeypatch.setenv("GITHUB_TOKEN", "ghs_test")
        return f

    return _install


@pytest.fixture(autouse=True)
def fake_docker(monkeypatch, tmp_path):
    """Answer Docker's read-only queries from a table instead of a daemon.

    Autouse because every preview and every reset now asks Docker what is still
    running on the repo, and no unit test may depend on — or wake — a real daemon.
    Tests that care populate the returned mapping of container name -> session id;
    an empty table means "nothing running", which is what most tests want.
    """
    from sciencehands.app import session_manager as sm

    runs = tmp_path / "runs"
    monkeypatch.setenv("SCIENCEHANDS_RUN_ROOT", str(runs))
    containers: dict = {}

    def _docker_out(args):
        if args[0] == "ps":
            return "\n".join(containers) + "\n"
        if args[0] == "inspect":
            session_id = containers.get(args[1])
            if session_id is None:
                # An agent container of someone else's: real mounts, none of
                # which is under our run root.
                return "/etc/localtime\n/var/lib/docker/volumes/x/_data\n"
            return f"/etc/localtime\n{runs / session_id / 'agent_conversations'}\n"
        return ""

    monkeypatch.setattr(sm, "_docker_out", _docker_out)
    monkeypatch.setattr(sm, "docker_stop_container", lambda cid: containers.pop(cid, None))
    return containers


# ---- survey ---------------------------------------------------------------
def test_survey_reports_admin_and_counts(fake_gh):
    fake_gh(
        **{
            "repo view": _proc(json.dumps(
                {"defaultBranchRef": {"name": "trunk"}, "viewerPermission": "ADMIN"}
            )),
            "issue list": _proc(json.dumps([{"number": 1}, {"number": 2}])),
            "pr list": _proc(json.dumps([{"number": 9}])),
            "branches/trunk": _proc(json.dumps({"protected": False})),
            "branches": _proc(json.dumps(
                [{"name": "trunk"}, {"name": "sciencehands/x"}]
            )),
            "graphql": _proc(json.dumps(
                {"data": {"repository": {"discussions": {"totalCount": 3}}}}
            )),
            "git/trees": _proc(json.dumps(
                {"tree": [{"type": "blob"}, {"type": "tree"}, {"type": "blob"}]}
            )),
        }
    )
    s = rr.survey(REPO)
    assert s.default_branch == "trunk"
    assert s.can_delete_issues is True
    assert s.total_issues == 4  # open + closed, both stubbed to 2
    assert s.discussions == 3
    assert s.other_branches == ["sciencehands/x"]  # default branch excluded
    assert s.tracked_files == 2  # blobs only, not tree entries
    assert s.can_force_push is True


def test_survey_preview_is_honest_about_a_non_admin_token():
    admin = rr.RepoSurvey(repo=REPO, can_delete_issues=True, open_issues=2)
    plain = rr.RepoSurvey(repo=REPO, can_delete_issues=False, open_issues=2)
    assert "-> deleted" in rr.render_survey(admin)
    # Promising deletion and then only closing would be a lie in the one place
    # the operator is deciding whether to proceed.
    assert "deleted if the token permits, else closed" in rr.render_survey(plain)
    assert "cannot be undone" in rr.render_survey(plain)


# ---- issue purge ----------------------------------------------------------
def test_issue_purge_stops_retrying_deletes_after_one_unauthorized(fake_gh, monkeypatch):
    # Two credentials, both refused: one probe each, never one per issue.
    monkeypatch.setattr(rr, "_deletion_credentials", lambda: [("a", {}), ("b", {})])

    def issue_cmd(args):
        if args[1] == "list":
            return _proc(json.dumps(
                [{"number": n, "state": "OPEN"} for n in (1, 2, 3)]
            ))
        if args[1] == "delete":
            return _proc(returncode=1, stderr="HTTP 403: Must have admin rights")
        return _proc()

    f = fake_gh(**{"issue": issue_cmd})
    deleted, closed = rr._purge_issues(REPO, log=lambda m: None)

    assert deleted == 0
    assert closed == 3
    # One probe per credential, then close-only — not one failed delete per issue.
    assert len(f.ran("issue", "delete")) == 2


def test_issue_purge_deletes_when_permitted(fake_gh):
    f = fake_gh(**{
        "issue list": _proc(json.dumps([{"number": 1, "state": "CLOSED"}])),
    })
    deleted, closed = rr._purge_issues(REPO, log=lambda m: None)
    assert (deleted, closed) == (1, 0)
    assert f.ran("issue", "close") == []


# ---- discussions ----------------------------------------------------------
def test_discussion_delete_terminates_when_nothing_can_be_deleted(fake_gh):
    """The list query keeps returning the same node; the loop must still end."""
    def graphql(args):
        if "deleteDiscussion" in " ".join(args):
            return _proc(returncode=1, stderr="forbidden")
        return _proc(json.dumps(
            {"data": {"repository": {"discussions": {"nodes": [
                {"id": "D_1", "title": "stuck"}
            ]}}}}
        ))

    fake_gh(**{"graphql": graphql})
    assert rr._delete_discussions(REPO, log=lambda m: None) == 0


# ---- ordering -------------------------------------------------------------
def test_reset_clears_content_before_installing_scaffolding(fake_gh, monkeypatch):
    fake_gh()
    order = []
    monkeypatch.setattr(rr, "stop_sessions", lambda *a, **k: order.append("sessions") or [])
    monkeypatch.setattr(rr, "reap_containers", lambda *a, **k: order.append("containers") or [])
    monkeypatch.setattr(rr, "_delete_discussions", lambda *a, **k: order.append("discussions") or 0)
    monkeypatch.setattr(rr, "_close_prs", lambda *a, **k: order.append("prs") or 0)
    monkeypatch.setattr(rr, "_purge_issues", lambda *a, **k: (order.append("issues"), (0, 0))[1])
    monkeypatch.setattr(rr, "_wipe_default_branch", lambda *a, **k: order.append("wipe"))
    monkeypatch.setattr(rr, "_delete_branches", lambda *a, **k: order.append("branches") or 0)
    monkeypatch.setattr(rr, "_install_scaffold", lambda *a, **k: order.append("scaffold"))
    monkeypatch.setattr(
        rr, "_clear_workflow_runs",
        lambda *a, delete=True, **k: (order.append("runs" if delete else "cancel-runs"), (0, 0))[1],
    )

    survey = rr.RepoSurvey(repo=REPO, other_branches=["sciencehands/x"])
    rr.reset_repo(REPO, survey_result=survey, log=lambda m: None)

    # The wipe must precede the install, or it would delete the scaffolding it
    # just added; branch deletion must precede it too, so a stale
    # sciencehands/team-setup branch cannot make the installer no-op.
    assert order.index("wipe") < order.index("scaffold")
    assert order.index("branches") < order.index("scaffold")
    # Live agents go down before anything on GitHub moves: one that is still
    # pushing while the wipe runs is what makes a reset "not take".
    assert order[0] == "sessions"
    # The Docker sweep comes second, not first: stop_sessions has each session's
    # recorded container id and its tmux pane, so it takes the ones it can name
    # and the sweep is left with the leaks.
    # Runs are cancelled before GitHub content moves (an in-flight render would
    # push into the wipe) and deleted after it. Issues, whose events start the
    # render workflow, are cleared only once the wipe has removed that workflow.
    assert order == [
        "sessions", "containers", "cancel-runs", "discussions", "prs",
        "wipe", "branches", "issues", "runs", "scaffold",
    ]


def test_no_scaffold_skips_the_installer(fake_gh, monkeypatch):
    fake_gh()
    for name in ("_delete_discussions", "_close_prs", "_delete_branches"):
        monkeypatch.setattr(rr, name, lambda *a, **k: 0)
    monkeypatch.setattr(rr, "_purge_issues", lambda *a, **k: (0, 0))
    monkeypatch.setattr(rr, "_wipe_default_branch", lambda *a, **k: None)
    called = []
    monkeypatch.setattr(rr, "_install_scaffold", lambda *a, **k: called.append(1))

    rr.reset_repo(REPO, survey_result=rr.RepoSurvey(repo=REPO),
                  install_scaffold=False, log=lambda m: None)
    assert called == []


def test_reset_requires_a_token(monkeypatch):
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.setattr(rr, "resolve_github_token_from_host", lambda repo: (None, ""))
    with pytest.raises(rr.ResetError, match="no GitHub App configured"):
        rr.reset_repo(REPO, survey_result=rr.RepoSurvey(repo=REPO))


def test_reset_rejects_a_bare_repo_name():
    with pytest.raises(rr.ResetError, match="OWNER/REPO"):
        rr.reset_repo("justaname")


def test_force_push_preflight_allows_an_unprotected_default_branch(fake_gh):
    f = fake_gh(**{
        "repos/o/r/branches/main": _proc(json.dumps({"protected": False})),
    })

    assert rr._force_push_allowed(REPO, "main", log=lambda m: None) is True
    assert f.ran("repos/o/r/branches/main")


def test_force_push_preflight_rejects_a_protected_default_branch(fake_gh):
    fake_gh(**{
        "repos/o/r/branches/main": _proc(json.dumps({"protected": True})),
    })

    assert rr._force_push_allowed(REPO, "main", log=lambda m: None) is False


def test_force_push_preflight_honors_explicit_force_push_allowance(fake_gh):
    fake_gh(**{
        "repos/o/r/branches/main": _proc(json.dumps({
            "protected": True,
            "protection": {"allow_force_pushes": {"enabled": True}},
        })),
    })

    assert rr._force_push_allowed(REPO, "main", log=lambda m: None) is True


def test_unreadable_force_push_state_uses_the_safe_pr_fallback(fake_gh):
    fake_gh(**{
        "repos/o/r/branches/main": _proc(returncode=1, stderr="HTTP 403"),
    })
    messages = []

    assert rr._force_push_allowed(REPO, "main", log=messages.append) is False
    assert "could not confirm" in messages[0]


def test_protected_branch_preview_warns_about_pr_without_promising_cleanup():
    out = rr.render_survey(rr.RepoSurvey(repo=REPO, can_force_push=False))

    assert "PR requiring human approval" in out
    assert "human must approve and merge" in out
    assert "other branches   unchanged" in out
    assert "force-pushed" not in out
    assert "-> deleted" not in out


def test_protected_main_opens_reset_pr_before_any_destructive_step(
    fake_gh, monkeypatch
):
    fake_gh(**{
        "repos/o/r/branches/main": _proc(json.dumps({"protected": True})),
    })
    touched = []
    monkeypatch.setattr(
        rr,
        "_open_reset_pull_request",
        lambda *a, **k: touched.append("reset-pr") or "https://github.com/o/r/pull/42",
    )
    for name in (
        "stop_sessions", "reap_containers", "_delete_discussions", "_close_prs",
        "_purge_issues", "_wipe_default_branch", "_delete_branches",
        "_install_scaffold",
    ):
        monkeypatch.setattr(
            rr,
            name,
            lambda *a, _name=name, **k: touched.append(_name),
        )

    report = rr.reset_repo(
        REPO, survey_result=rr.RepoSurvey(repo=REPO), log=lambda m: None
    )

    assert touched == ["reset-pr"]
    assert report.reset_pr_url == "https://github.com/o/r/pull/42"
    assert report.default_branch_wiped is False
    assert report.scaffold_installed is False
    assert "human must approve and merge" in report.warnings[0]
    assert "https://github.com/o/r/pull/42" in rr.render_report(REPO, report)


def test_reset_pull_request_is_created_as_a_draft(fake_gh, monkeypatch):
    f = fake_gh(**{
        "pr create": _proc("https://github.com/o/r/pull/42\n"),
    })

    def fake_run(args, **kwargs):
        if args[:3] == ["git", "clone", "--quiet"]:
            (Path(args[-1])).mkdir(parents=True)
        return subprocess.CompletedProcess(args=args, returncode=0, stdout="", stderr="")

    from pathlib import Path

    monkeypatch.setattr(rr.subprocess, "run", fake_run)
    url = rr._open_reset_pull_request(REPO, "main", "ghs_test", log=lambda m: None)

    assert url == "https://github.com/o/r/pull/42"
    create, = f.ran("pr", "create")
    assert "--draft" in create


# ---- --copy-from -----------------------------------------------------------
def _git(cwd, *args):
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture
def local_remotes(monkeypatch, tmp_path):
    """Serve ``owner/repo`` clone URLs from bare repos under tmp_path.

    A clone with the token ``ghs_bad`` is refused, the way GitHub refuses a token
    that cannot see the repo.
    """
    root = tmp_path / "remotes"

    def fake_clone_url(repo, token=None, host=None):
        if token == "ghs_bad":
            return str(root / "denied" / f"{token}.git")
        return str(root / f"{repo}.git")

    monkeypatch.setattr(rr, "clone_url", fake_clone_url)

    def make(repo, files):
        work = tmp_path / "work" / repo
        work.mkdir(parents=True)
        _git(work, "init", "-q", "-b", "main")
        for rel, text in files.items():
            (work / rel).parent.mkdir(parents=True, exist_ok=True)
            (work / rel).write_text(text)
        _git(work, "add", "-A")
        _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
        bare = root / f"{repo}.git"
        bare.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", "-q", "--bare", str(work), str(bare)], check=True)
        return bare

    return make


def _tree(path):
    return sorted(
        str(p.relative_to(path)) for p in path.rglob("*")
        if p.is_file() and ".git" not in p.relative_to(path).parts
    )


def test_copy_source_takes_files_without_history_or_scaffold(fake_gh, local_remotes):
    fake_gh()
    bare = local_remotes("src/data", {
        "README.md": "# source\n",
        "src/model.py": "x = 1\n",
        ".github/workflows/ci.yaml": "on: push\n",
        ".github/workflows/render_team.yaml": "stale roster workflow\n",
        ".github/team-discussion.json": '{"id": "D_source"}\n',
    })

    src = rr.fetch_copy_source("src/data", log=lambda m: None)
    try:
        assert src.repo == "src/data"
        assert src.sha == _git(bare, "rev-parse", "HEAD").strip()
        assert not (src.path / ".git").exists()
        # The setup PR installs the workflow, and the discussion id would point
        # into the source repo, so neither is copied.
        assert _tree(src.path) == [".github/workflows/ci.yaml", "README.md", "src/model.py"]
        assert src.files == 3
    finally:
        src.cleanup()
    assert not src.path.exists()


def test_copy_source_accepts_a_url(fake_gh, local_remotes):
    fake_gh()
    local_remotes("src/data", {"a.txt": "a"})
    src = rr.fetch_copy_source("https://github.com/src/data", log=lambda m: None)
    src.cleanup()
    assert src.repo == "src/data"


def test_copy_source_falls_back_to_the_next_credential(fake_gh, local_remotes, monkeypatch):
    # The App is usually not installed on the source repo.
    fake_gh()
    monkeypatch.setenv("GH_TOKEN", "ghs_bad")
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_bad")
    monkeypatch.setenv("SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN", "ghs_ok")
    local_remotes("src/data", {"a.txt": "a"})
    logs = []

    src = rr.fetch_copy_source("src/data", log=logs.append)
    src.cleanup()
    assert any("(provisioning token)" in m for m in logs)


def test_unreadable_copy_source_fails_without_leaking_the_token(fake_gh, local_remotes, monkeypatch):
    fake_gh()
    monkeypatch.setenv("GH_TOKEN", "ghs_bad")
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_bad")
    with pytest.raises(rr.ResetError) as error:
        rr.fetch_copy_source("src/missing", log=lambda m: None)
    msg = str(error.value)
    assert "could not read src/missing" in msg
    assert "App token" in msg
    assert "ghs_bad" not in msg


def _add_commit(bare, tmp_path, files, *, branch="main", tag=None):
    """Push one more commit (and optionally a tag) onto ``branch`` of ``bare``."""
    work = tmp_path / f"extra-{len(list(tmp_path.glob('extra-*')))}"
    subprocess.run(["git", "clone", "-q", str(bare), str(work)], check=True)
    _git(work, "checkout", "-q", "-B", branch)
    for rel, text in files.items():
        (work / rel).write_text(text)
    _git(work, "add", "-A")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "more")
    if tag:
        _git(work, "tag", tag)
    _git(work, "push", "-q", "origin", branch, *([tag] if tag else []))
    return _git(work, "rev-parse", "HEAD").strip()


@pytest.mark.parametrize("spelling", ["full", "short", "tag", "branch"])
def test_copy_ref_takes_the_tree_at_that_commit(fake_gh, local_remotes, tmp_path, spelling):
    fake_gh()
    bare = local_remotes("src/data", {"a.txt": "v1"})
    old = _git(bare, "rev-parse", "main").strip()
    pinned = _add_commit(bare, tmp_path, {"b.txt": "v2"}, branch="dev", tag="v2")
    _add_commit(bare, tmp_path, {"a.txt": "v3", "c.txt": "tip"})  # main moves on
    ref, sha = {
        "full": (old, old),
        "short": (old[:7], old),
        "tag": ("v2", pinned),
        "branch": ("dev", pinned),
    }[spelling]

    src = rr.fetch_copy_source("src/data", ref=ref, log=lambda m: None)
    try:
        assert src.sha == sha
        assert not (src.path / ".git").exists()
        expected = ["a.txt"] if sha == old else ["a.txt", "b.txt"]
        assert _tree(src.path) == expected
        assert (src.path / "a.txt").read_text() == "v1"
    finally:
        src.cleanup()


def test_unknown_copy_ref_fails_and_cleans_up(fake_gh, local_remotes, monkeypatch, tmp_path):
    fake_gh()
    local_remotes("src/data", {"a.txt": "a"})
    made = []
    real_mkdtemp = rr.tempfile.mkdtemp
    monkeypatch.setattr(
        rr.tempfile, "mkdtemp", lambda **k: made.append(real_mkdtemp(**k)) or made[-1]
    )
    with pytest.raises(rr.ResetError, match="src/data has no commit, tag, or branch 'nope'"):
        rr.fetch_copy_source("src/data", ref="nope", log=lambda m: None)
    assert made and not Path(made[0]).exists()


@pytest.mark.parametrize("ref", ["", "  ", "--upload-pack=x"])
def test_copy_ref_rejects_option_like_or_empty_refs(ref):
    with pytest.raises(rr.ResetError, match="--copy-ref"):
        rr.fetch_copy_source("src/data", ref=ref)


def test_cli_copy_ref_needs_copy_from(stub_reset, monkeypatch):
    monkeypatch.setattr(
        "sys.argv", ["sciencehands", "reset-repo", "--repo", REPO, "--copy-ref", "abc1234"]
    )
    with pytest.raises(SystemExit):
        cli.main()
    assert stub_reset == []


def test_cli_passes_copy_ref_through(monkeypatch, tmp_path):
    (tmp_path / "snap" / "d").mkdir(parents=True)
    src = rr.CopySource(repo="src/data", sha="0" * 40, path=tmp_path / "snap" / "d", files=0)
    seen = {}
    monkeypatch.setattr(rr, "ensure_token", lambda repo: "test")
    monkeypatch.setattr(rr, "survey", lambda repo: rr.RepoSurvey(repo=repo))
    monkeypatch.setattr(
        rr, "fetch_copy_source", lambda source, ref=None: seen.update(ref=ref) or src
    )
    monkeypatch.setattr(rr, "reset_repo", lambda *a, **k: rr.ResetReport())
    monkeypatch.setattr(
        "sys.argv",
        ["sciencehands", "reset-repo", "--repo", REPO, "--copy-from", "src/data",
         "--copy-ref", "abc1234", "--yes"],
    )
    assert cli.main() == 0
    assert seen["ref"] == "abc1234"


def test_copy_source_rejects_a_bare_name():
    with pytest.raises(rr.ResetError, match="OWNER/REPO"):
        rr.fetch_copy_source("justaname")


@pytest.mark.parametrize("source_readme", [True, False])
def test_wipe_with_copy_from_pushes_one_commit_of_the_snapshot(
    fake_gh, local_remotes, source_readme
):
    fake_gh()
    target = local_remotes(REPO, {"README.md": "# old\n", "old.txt": "gone"})
    files = {"data/x.csv": "1,2\n"}
    if source_readme:
        files["README.md"] = "# source\n"
    local_remotes("src/data", files)
    src = rr.fetch_copy_source("src/data", log=lambda m: None)
    try:
        rr._wipe_default_branch(REPO, "main", "ghs_test", lambda m: None, copy_from=src)
    finally:
        src.cleanup()

    assert _git(target, "rev-list", "--count", "main").strip() == "1"
    assert _git(target, "log", "-1", "--format=%s", "main").strip() == (
        f"Reset repository for ScienceHands from {src.label}"
    )
    assert _git(target, "ls-tree", "-r", "--name-only", "main").split() == [
        "README.md", "data/x.csv",
    ]
    readme = _git(target, "show", "main:README.md")
    if source_readme:
        assert readme == "# source\n"
    else:
        assert "Managed by [ScienceHands]" in readme


def test_reset_hands_copy_from_to_the_wipe_and_reports_it(fake_gh, monkeypatch, tmp_path):
    fake_gh()
    for name in ("_delete_discussions", "_close_prs", "_delete_branches"):
        monkeypatch.setattr(rr, name, lambda *a, **k: 0)
    monkeypatch.setattr(rr, "_purge_issues", lambda *a, **k: (0, 0))
    seen = {}
    monkeypatch.setattr(
        rr, "_wipe_default_branch", lambda *a, copy_from=None, **k: seen.update(src=copy_from)
    )
    src = rr.CopySource(repo="src/data", sha="0123456789abcdef", path=tmp_path, files=3)

    report = rr.reset_repo(REPO, survey_result=rr.RepoSurvey(repo=REPO),
                           install_scaffold=False, copy_from=src, log=lambda m: None)

    assert seen["src"] is src
    assert report.copied_from == "src/data@01234567"
    assert "content copied from   src/data@01234567" in rr.render_report(REPO, report)


def test_protected_main_puts_the_snapshot_in_the_reset_pr(fake_gh, monkeypatch, tmp_path):
    fake_gh(**{"repos/o/r/branches/main": _proc(json.dumps({"protected": True}))})
    seen = {}

    def fake_open(*a, copy_from=None, **k):
        seen["src"] = copy_from
        return "https://github.com/o/r/pull/42"

    monkeypatch.setattr(rr, "_open_reset_pull_request", fake_open)
    src = rr.CopySource(repo="src/data", sha="0123456789abcdef", path=tmp_path, files=3)

    report = rr.reset_repo(REPO, survey_result=rr.RepoSurvey(repo=REPO),
                           copy_from=src, log=lambda m: None)

    assert seen["src"] is src
    assert "content in reset PR   src/data@01234567" in rr.render_report(REPO, report)


def test_survey_names_the_copy_source(tmp_path):
    src = rr.CopySource(repo="src/data", sha="0123456789abcdef", path=tmp_path, files=3)
    out = rr.render_survey(rr.RepoSurvey(repo=REPO), copy_from=src)
    assert "force-pushed to a single commit (content of src/data@01234567, 3 file(s))" in out
    assert "README only" not in out


def test_cli_unreadable_copy_source_stops_before_the_prompt(stub_reset, monkeypatch):
    def _refuse(source, ref=None):
        raise rr.ResetError(f"could not read {source}")

    monkeypatch.setattr(rr, "fetch_copy_source", _refuse)
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("must not prompt"))
    monkeypatch.setattr(
        "sys.argv",
        ["sciencehands", "reset-repo", "--repo", REPO, "--copy-from", "src/data", "--yes"],
    )
    with pytest.raises(SystemExit, match="could not read src/data"):
        cli.main()
    assert stub_reset == []


def test_cli_copy_from_reaches_the_reset_and_is_cleaned_up(monkeypatch, tmp_path):
    snapshot_dir = tmp_path / "snap" / "data"
    snapshot_dir.mkdir(parents=True)
    src = rr.CopySource(repo="src/data", sha="0123456789abcdef", path=snapshot_dir, files=0)
    monkeypatch.setattr(rr, "ensure_token", lambda repo: "test")
    monkeypatch.setattr(rr, "survey", lambda repo: rr.RepoSurvey(repo=repo))
    monkeypatch.setattr(rr, "fetch_copy_source", lambda source, ref=None: src)
    seen = {}
    monkeypatch.setattr(
        rr, "reset_repo",
        lambda *a, copy_from=None, **k: seen.update(src=copy_from) or rr.ResetReport(),
    )
    monkeypatch.setattr(
        "sys.argv",
        ["sciencehands", "reset-repo", "--repo", REPO, "--copy-from", "src/data", "--yes"],
    )

    assert cli.main() == 0
    assert seen["src"] is src
    assert not snapshot_dir.parent.exists()


# ---- confirmation ---------------------------------------------------------
@pytest.fixture
def stub_reset(monkeypatch):
    """Track whether the destructive call was reached."""
    ran = []
    monkeypatch.setattr(rr, "ensure_token", lambda repo: "test")
    monkeypatch.setattr(rr, "survey", lambda repo: rr.RepoSurvey(repo=repo))
    monkeypatch.setattr(
        rr, "reset_repo", lambda *a, **k: ran.append(1) or rr.ResetReport()
    )
    return ran


def test_declining_the_prompt_changes_nothing(stub_reset, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: "n")
    monkeypatch.setattr("sys.argv", ["sciencehands", "reset-repo", "--repo", REPO])
    assert cli.main() == 1
    assert stub_reset == []
    assert "aborted" in capsys.readouterr().out


@pytest.mark.parametrize("answer", ["", "no", "Y E S", "yes please", "q"])
def test_only_an_explicit_yes_proceeds(stub_reset, monkeypatch, answer):
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: answer)
    monkeypatch.setattr("sys.argv", ["sciencehands", "reset-repo", "--repo", REPO])
    assert cli.main() == 1
    assert stub_reset == []


@pytest.mark.parametrize("answer", ["y", "Y", "yes", " YES "])
def test_an_explicit_yes_proceeds(stub_reset, monkeypatch, answer):
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: answer)
    monkeypatch.setattr("sys.argv", ["sciencehands", "reset-repo", "--repo", REPO])
    assert cli.main() == 0
    assert stub_reset == [1]


def test_non_interactive_stdin_refuses_rather_than_reading_it(stub_reset, monkeypatch, capsys):
    """A piped stdin must not be able to answer an irreversible prompt."""
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    monkeypatch.setattr("builtins.input", lambda _: "y")  # would say yes if consulted
    monkeypatch.setattr("sys.argv", ["sciencehands", "reset-repo", "--repo", REPO])
    assert cli.main() == 1
    assert stub_reset == []
    assert "--yes" in capsys.readouterr().err


def test_yes_flag_skips_the_prompt_entirely(stub_reset, monkeypatch):
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    def _boom(_):
        raise AssertionError("must not prompt when --yes is passed")
    monkeypatch.setattr("builtins.input", _boom)
    monkeypatch.setattr(
        "sys.argv", ["sciencehands", "reset-repo", "--repo", REPO, "--yes"]
    )
    assert cli.main() == 0
    assert stub_reset == [1]


def test_repo_is_required_and_never_inferred(monkeypatch):
    """The control commands infer --repo; a destructive wipe must not."""
    monkeypatch.setattr("sys.argv", ["sciencehands", "reset-repo"])
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 2  # argparse usage error, not a reset


# ---- token resolution -----------------------------------------------------
def test_ensure_token_publishes_to_env_for_gh_and_git(monkeypatch):
    """`gh` and the git auth URL both read the environment, not a return value."""
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(rr, "resolve_github_token_from_host", lambda repo: ("ghs_x", "github-app"))
    assert rr.ensure_token(REPO) == "github-app"
    import os

    assert os.environ["GH_TOKEN"] == "ghs_x"
    assert os.environ["GITHUB_TOKEN"] == "ghs_x"


def test_ensure_token_raises_when_nothing_is_configured(monkeypatch):
    monkeypatch.setattr(rr, "resolve_github_token_from_host", lambda repo: (None, ""))
    with pytest.raises(rr.ResetError, match="no GitHub App configured"):
        rr.ensure_token(REPO)


def test_ensure_token_refuses_a_personal_token_from_the_environment(monkeypatch):
    """The reset acts as the GitHub App, like the agents; a token in the env is not one."""
    monkeypatch.setattr(rr, "resolve_github_token_from_host", lambda repo: ("ghp_pat", "env-or-file"))
    with pytest.raises(rr.ResetError, match="no GitHub App configured"):
        rr.ensure_token(REPO)


def test_reset_gh_uses_minted_token_instead_of_cached_daemon_token(monkeypatch, tmp_path):
    from sciencehands import github as gh_mod

    token_file = tmp_path / "gh_token"
    token_file.write_text("ghs_revoked")
    monkeypatch.setenv(gh_mod.GH_TOKEN_FILE_ENV, str(token_file))
    monkeypatch.setenv("SCIENCEHANDS_GITHUB_HOST", "github.nlr.gov")
    monkeypatch.setenv("GH_TOKEN", "")
    monkeypatch.setenv("GITHUB_TOKEN", "")
    monkeypatch.setattr(rr, "resolve_github_token_from_host", lambda repo: ("ghs_fresh", "github-app"))
    rr.ensure_token(REPO)
    calls = []

    def fake_run(args, **kwargs):
        calls.append(kwargs["env"])
        return _proc()

    monkeypatch.setattr(gh_mod, "run", fake_run)
    rr.gh(["api", f"repos/{REPO}/branches/main"])
    rr.gh(["pr", "create", "--repo", REPO])
    for env in calls:
        assert env["GH_TOKEN"] == "ghs_fresh"
        assert env["GH_ENTERPRISE_TOKEN"] == "ghs_fresh"
        assert env["GH_HOST"] == "github.nlr.gov"

    creds = dict(rr._deletion_credentials())
    assert creds["App token"]["GH_ENTERPRISE_TOKEN"] == "ghs_fresh"
    rr.gh(["api", f"repos/{REPO}/actions/runs"], env=creds["your gh login"])
    assert "GH_TOKEN" not in calls[-1]
    assert "GH_ENTERPRISE_TOKEN" not in calls[-1]


def test_stale_published_token_file_is_ignored(tmp_path, monkeypatch):
    """A leftover file from a stopped daemon must not shadow a working credential."""
    import time as _time

    from sciencehands import github as gh_mod

    token_file = tmp_path / "gh_token"
    token_file.write_text("ghs_expired")
    monkeypatch.setenv(gh_mod.GH_TOKEN_FILE_ENV, str(token_file))

    assert gh_mod._rotating_token() == "ghs_expired"  # fresh: used

    old = _time.time() - (gh_mod.STALE_TOKEN_FILE_S + 60)
    import os as _os

    _os.utime(token_file, (old, old))
    assert gh_mod._rotating_token() == ""  # aged out


def test_app_config_is_preferred_over_a_published_file(monkeypatch):
    """The file is a cache for containers; a host with the key should mint."""
    from sciencehands import github as gh_mod

    monkeypatch.setattr(gh_mod, "load_github_token", lambda: "ghp_stale_pat")

    class FakeManager:
        @classmethod
        def from_env(cls, repo=""):
            return cls()

        def current(self):
            return "ghs_fresh"

    import sciencehands.app.gh_app_auth as auth

    monkeypatch.setattr(auth, "InstallationTokenManager", FakeManager)
    assert gh_mod.resolve_github_token_from_host(REPO) == ("ghs_fresh", "github-app")


def test_falls_back_to_env_when_no_app_is_configured(monkeypatch):
    from sciencehands import github as gh_mod

    monkeypatch.setattr(gh_mod, "load_github_token", lambda: "ghp_pat")

    class NoApp:
        @classmethod
        def from_env(cls, repo=""):
            return None

    import sciencehands.app.gh_app_auth as auth

    monkeypatch.setattr(auth, "InstallationTokenManager", NoApp)
    assert gh_mod.resolve_github_token_from_host(REPO) == ("ghp_pat", "env-or-file")


# ---- scaffolding arrives as an open, mergeable PR --------------------------
BASE_SHA = "b" * 40
HEAD_SHA = "h" * 40
TREE_SHA = "t" * 40
REBASED_SHA = "r" * 40
STALE_SHA = "0" * 40


@pytest.fixture
def scaffold_gh(fake_gh, monkeypatch):
    """`gh` wired for _install_scaffold, with the installer itself stubbed out.

    Defaults describe the case that broke in the field: the setup branch was cut
    from a base the default branch has since moved off.
    """
    import sciencehands.app.team_setup as team_setup

    monkeypatch.setattr(team_setup, "_initialize_team_on_repo", lambda *a, **k: True)
    monkeypatch.setattr(rr, "MERGEABILITY_DELAY_S", 0)

    def _install(**overrides):
        base = {
            "pr list": _proc(json.dumps([{"number": 309}])),
            "pr view": _proc(json.dumps({"mergeable": "MERGEABLE"})),
            f"git/ref/heads/{rr.SCAFFOLD_BRANCH}": _proc(
                json.dumps({"object": {"sha": HEAD_SHA}})
            ),
            "git/ref/heads/main": _proc(json.dumps({"object": {"sha": BASE_SHA}})),
            "git/commits/": _proc(json.dumps({
                "sha": HEAD_SHA,
                "message": "sciencehands: install team-management workflow and scripts",
                "tree": {"sha": TREE_SHA},
                "parents": [{"sha": STALE_SHA}],
            })),
            "-X POST": _proc(json.dumps({"sha": REBASED_SHA})),
        }
        base.update(overrides)
        return fake_gh(**base)

    return _install


def test_the_setup_pr_is_left_open_rather_than_merged(scaffold_gh):
    f = scaffold_gh()
    report = rr.ResetReport()
    rr._install_scaffold(REPO, "main", "ghs_test", report, log=lambda m: None)

    assert report.scaffold_pr == 309
    assert report.scaffold_mergeable is True
    assert report.warnings == []
    # A reset should leave the repo looking fresh: blank default branch plus a
    # setup PR someone reviews. Merging it here (or moving main onto its head,
    # which GitHub records as a merge) leaves nothing to review.
    assert [c for c in f.calls if c[:2] == ["pr", "merge"]] == []
    assert f.ran("PATCH", "git/refs/heads/main") == []
    assert f.ran("DELETE", f"git/refs/heads/{rr.SCAFFOLD_BRANCH}") == []


def test_a_stale_base_is_replanted_so_the_pr_cannot_conflict(scaffold_gh):
    f = scaffold_gh()
    rr._install_scaffold(REPO, "main", "ghs_test", rr.ResetReport(), log=lambda m: None)

    # One commit carrying the scaffold tree, parented on the *current* default
    # head: that is what "Base branch was modified" and the TEAM.md / team.json
    # conflicts were about.
    post, = f.ran("-X", "POST", "git/commits")
    assert f"tree={TREE_SHA}" in post
    assert f"parents[]={BASE_SHA}" in post
    move, = f.ran("PATCH", f"git/refs/heads/{rr.SCAFFOLD_BRANCH}")
    assert f"sha={REBASED_SHA}" in move
    assert "force=true" in move


def test_a_branch_already_on_the_current_head_is_left_untouched(scaffold_gh):
    f = scaffold_gh(**{
        "git/commits/": _proc(json.dumps({
            "sha": HEAD_SHA, "message": "m", "tree": {"sha": TREE_SHA},
            "parents": [{"sha": BASE_SHA}],
        })),
    })
    rr._install_scaffold(REPO, "main", "ghs_test", rr.ResetReport(), log=lambda m: None)
    # Rewriting a branch that is already correct would churn the PR for nothing.
    assert f.ran("-X", "POST", "git/commits") == []
    assert f.ran("PATCH") == []


def test_a_failed_replant_warns_but_still_reports_the_pr(scaffold_gh):
    scaffold_gh(**{"-X POST": _proc(returncode=1, stderr="422 Unprocessable")})
    report = rr.ResetReport()
    rr._install_scaffold(REPO, "main", "ghs_test", report, log=lambda m: None)
    assert report.scaffold_pr == 309
    assert "may need a rebase" in report.warnings[0]


def test_a_conflicting_pr_is_reported_not_silently_accepted(scaffold_gh):
    scaffold_gh(**{"pr view": _proc(json.dumps({"mergeable": "CONFLICTING"}))})
    report = rr.ResetReport()
    rr._install_scaffold(REPO, "main", "ghs_test", report, log=lambda m: None)
    assert report.scaffold_mergeable is False
    assert "still reports conflicts" in report.warnings[0]


def test_mergeability_is_polled_and_unknown_is_not_called_a_conflict(scaffold_gh):
    f = scaffold_gh(**{"pr view": _proc(json.dumps({"mergeable": "UNKNOWN"}))})
    report = rr.ResetReport()
    rr._install_scaffold(REPO, "main", "ghs_test", report, log=lambda m: None)
    # GitHub computes mergeability asynchronously: the first read after a create or
    # force-push is always UNKNOWN, so one read would report a false conflict.
    assert len(f.ran("pr", "view")) == rr.MERGEABILITY_TRIES
    assert report.scaffold_mergeable is None
    assert report.warnings == []


def test_a_missing_setup_pr_is_reported_rather_than_passing_silently(scaffold_gh):
    scaffold_gh(**{"pr list": _proc(json.dumps([]))})
    report = rr.ResetReport()
    rr._install_scaffold(REPO, "main", "ghs_test", report, log=lambda m: None)
    assert report.scaffold_installed is False
    assert report.scaffold_pr is None
    assert "not installed" in report.warnings[0]


def test_reset_installs_scaffold_under_its_own_reset_hold(scaffold_gh):
    scaffold_gh()
    control.set_reset_hold(REPO, "active")
    report = rr.ResetReport()
    with control.lifecycle_lock(REPO):
        rr._install_scaffold(REPO, "main", "ghs_test", report, log=lambda m: None)
    assert report.scaffold_installed is True
    assert "team scaffolding was not installed" not in report.warnings


def test_a_failed_installer_stops_before_touching_any_ref(fake_gh, monkeypatch):
    import sciencehands.app.team_setup as team_setup

    monkeypatch.setattr(team_setup, "_initialize_team_on_repo", lambda *a, **k: False)
    f = fake_gh()
    report = rr.ResetReport()
    rr._install_scaffold(REPO, "main", "ghs_test", report, log=lambda m: None)
    assert report.warnings == ["team scaffolding was not installed"]
    assert f.ran("PATCH") == [] and f.ran("-X", "POST") == []


def test_reset_passes_the_surveyed_default_branch_to_the_installer(fake_gh, monkeypatch):
    """The replant reads the real branch ref; assuming "main" would 404."""
    fake_gh()
    for name in ("_delete_discussions", "_close_prs", "_delete_branches"):
        monkeypatch.setattr(rr, name, lambda *a, **k: 0)
    monkeypatch.setattr(rr, "_purge_issues", lambda *a, **k: (0, 0))
    monkeypatch.setattr(rr, "_wipe_default_branch", lambda *a, **k: None)
    seen = []
    monkeypatch.setattr(rr, "_install_scaffold",
                        lambda repo, branch, *a, **k: seen.append(branch))

    rr.reset_repo(REPO, survey_result=rr.RepoSurvey(repo=REPO, default_branch="trunk"),
                  log=lambda m: None)
    assert seen == ["trunk"]


def test_the_preview_promises_a_pr_not_a_merge():
    out = rr.render_survey(rr.RepoSurvey(repo=REPO, default_branch="trunk"))
    assert "left open for you" in out
    assert "review and merge onto trunk" in out


def test_the_report_names_the_open_pr_and_its_mergeability():
    assert "setup PR #309 open, merges cleanly" in rr.render_report(
        REPO, rr.ResetReport(scaffold_pr=309, scaffold_mergeable=True)
    )
    assert "setup PR #309 open, CONFLICTING" in rr.render_report(
        REPO, rr.ResetReport(scaffold_pr=309, scaffold_mergeable=False)
    )
    assert "mergeability still pending" in rr.render_report(
        REPO, rr.ResetReport(scaffold_pr=309)
    )
    assert "scaffolding           not installed" in rr.render_report(
        REPO, rr.ResetReport()
    )


# ---- live sessions --------------------------------------------------------
def _registry(tmp_path, monkeypatch, sessions):
    path = tmp_path / "sessions.json"
    path.write_text(json.dumps({"sessions": sessions}))
    monkeypatch.setenv("SCIENCEHANDS_SESSION_REGISTRY", str(path))
    return path


def test_active_sessions_checks_every_registered_status_for_the_repo(tmp_path, monkeypatch):
    _registry(tmp_path, monkeypatch, {
        "sh_coadvisor_o__r": {"session_id": "sh_coadvisor_o__r", "repo": REPO,
                              "status": "running"},
        "sh_cosolver_o__r__issue12": {"session_id": "sh_cosolver_o__r__issue12",
                                      "repo": REPO, "status": "paused"},
        "sh_dead": {"session_id": "sh_dead", "repo": REPO, "status": "stopped"},
        "sh_other": {"session_id": "sh_other", "repo": "o/other", "status": "running"},
    })
    # A paused session still holds a container and resumes on its own inbox, so
    # it counts as live for the purposes of "will this race my reset".
    assert rr.active_sessions(REPO) == [
        "sh_coadvisor_o__r", "sh_cosolver_o__r__issue12", "sh_dead"
    ]


def test_active_sessions_tolerates_a_missing_registry(tmp_path, monkeypatch):
    monkeypatch.setenv("SCIENCEHANDS_SESSION_REGISTRY", str(tmp_path / "nope.json"))
    assert rr.active_sessions(REPO) == []


def test_preview_promises_to_stop_the_live_sessions(tmp_path, monkeypatch):
    _registry(tmp_path, monkeypatch, {
        "sh_coadvisor_o__r": {"session_id": "sh_coadvisor_o__r", "repo": REPO,
                              "status": "running"},
    })
    out = rr.render_survey(rr.RepoSurvey(repo=REPO))
    # A live agent is the root cause of a reset that "didn't take": it re-opens
    # issues and pushes TEAM.md while the wipe is running. The reset stops them
    # itself now, so the preview must say so — the prompt that follows is the
    # operator's consent to that teardown, not a to-do list for them.
    assert "  live sessions    1 -> stopped first  [sh_coadvisor_o__r]" in out
    assert "anything they had not pushed is orphaned" in out
    assert f"sciencehands stop --repo {REPO}" not in out


def test_preview_stays_quiet_when_nothing_is_running(tmp_path, monkeypatch):
    _registry(tmp_path, monkeypatch, {})
    assert "still live" not in rr.render_survey(rr.RepoSurvey(repo=REPO))


# ---- tearing down live sessions -------------------------------------------
@pytest.fixture
def fake_teardown(monkeypatch):
    """Record the container/tmux reaping instead of performing it."""
    from sciencehands.app import session_manager as sm

    calls = []
    removed = set()
    def stop_container(cid):
        calls.append(("docker", cid))
        removed.add(cid)
    def containers(session):
        path = Path(session.workspace_dir) / "container.id" if session.workspace_dir else None
        cid = path.read_text().strip() if path and path.exists() else None
        return [cid] if cid and cid not in removed else []
    monkeypatch.setattr(sm, "docker_stop_container", stop_container)
    monkeypatch.setattr(sm, "session_container_ids", containers)
    monkeypatch.setattr(sm, "session_runner_alive", lambda session: False)
    monkeypatch.setattr(
        sm, "tmux_kill_session", lambda name: calls.append(("tmux", name))
    )
    return calls


def _row(tmp_path, sid, *, repo=REPO, status="running", container_id=None):
    row = {
        "session_id": sid,
        "role": "coadvisor",
        "repo": repo,
        "status": status,
        "tmux_session_name": f"tmux_{sid}",
        "workspace_dir": "",
    }
    if container_id is not None:
        workspace = tmp_path / f"ws_{sid}"
        workspace.mkdir()
        (workspace / "container.id").write_text(f"{container_id}\n")
        row["workspace_dir"] = str(workspace)
    return row


def test_stop_sessions_reaps_the_container_before_the_pane(
    tmp_path, monkeypatch, fake_teardown
):
    """Order matters: killing tmux does not unwind the runner's
    ``with DockerWorkspace(...)`` block, so a container reaped second is a
    container leaked for the life of the host.
    """
    registry = _registry(tmp_path, monkeypatch, {
        "a": _row(tmp_path, "sh_coadvisor_o__r", container_id="c0ffee"),
    })
    assert rr.stop_sessions(REPO, log=lambda m: None) == ["sh_coadvisor_o__r"]
    assert fake_teardown == [("docker", "c0ffee"), ("tmux", "tmux_sh_coadvisor_o__r")]
    # Written back so a machine with no daemon running does not keep reporting a
    # session that is already dead.
    assert json.loads(registry.read_text())["sessions"]["a"]["status"] == "stopped"


def test_new_work_routes_as_a_fresh_launch_after_reset_teardown(
    tmp_path, monkeypatch, fake_teardown
):
    from sciencehands.app.data_models import Trigger
    from sciencehands.app.session_manager import SessionManager, SessionRegistry

    sid = "sh_coadvisor_o__r_0"
    registry = _registry(tmp_path, monkeypatch, {sid: _row(tmp_path, sid)})
    control.record_stopped(REPO, [sid])
    rr.stop_sessions(REPO, log=lambda m: None)
    rr.discard_queued_work(REPO)

    manager = SessionManager("coadvisor", registry=SessionRegistry(registry), max_cosolvers=1)
    decision = manager.route_trigger(Trigger(
        kind="issue", url="", title="t", body=None, actor=None, key="k", repo=REPO, number=1,
    ))
    assert [(t.session.session_id, t.action) for t in decision.targets] == [
        (sid, "create_and_send")
    ]


def test_stop_sessions_cleans_crashed_sessions_but_leaves_other_repos_alone(
    tmp_path, monkeypatch, fake_teardown
):
    registry = _registry(tmp_path, monkeypatch, {
        "live": _row(tmp_path, "sh_cosolver_o__r__issue12", container_id="keepme"),
        "dead": _row(tmp_path, "sh_old_o__r", status="crashed", container_id="dead"),
        "other": _row(tmp_path, "sh_coadvisor_o__other", repo="o/other",
                      container_id="innocent"),
    })
    assert rr.stop_sessions(REPO, log=lambda m: None) == ["sh_cosolver_o__r__issue12", "sh_old_o__r"]
    assert [cid for kind, cid in fake_teardown if kind == "docker"] == ["keepme", "dead"]
    rows = json.loads(registry.read_text())["sessions"]
    assert rows["other"]["status"] == "running"  # another repo's daemon is not ours
    assert rows["dead"]["status"] == "stopped"


def test_stop_sessions_still_kills_the_pane_when_no_container_was_recorded(
    tmp_path, monkeypatch, fake_teardown
):
    """A runner that died before starting its container leaves no container.id."""
    _registry(tmp_path, monkeypatch, {"a": _row(tmp_path, "sh_coadvisor_o__r")})
    assert rr.stop_sessions(REPO, log=lambda m: None) == ["sh_coadvisor_o__r"]
    assert fake_teardown == [("tmux", "tmux_sh_coadvisor_o__r")]


def test_stop_sessions_is_a_no_op_without_a_registry(tmp_path, monkeypatch, fake_teardown):
    monkeypatch.setenv("SCIENCEHANDS_SESSION_REGISTRY", str(tmp_path / "nope.json"))
    assert rr.stop_sessions(REPO, log=lambda m: None) == []
    assert fake_teardown == []


@pytest.mark.parametrize("prefix", ["swe", "swe-agent"])
@pytest.mark.parametrize("source", ["workspace", "container"])
def test_stop_sessions_recovers_orphan_swe_role(
    tmp_path, monkeypatch, fake_docker, fake_teardown, prefix, source
):
    from sciencehands.app import session_manager as sm

    registry = _registry(tmp_path, monkeypatch, {})
    sid = f"sh_{prefix}_o__r__123"
    other_sid = f"sh_{prefix}_o__other__123"
    workspace = sm.run_root() / sid
    other_workspace = sm.run_root() / other_sid
    if source == "workspace":
        workspace.mkdir(parents=True)
        other_workspace.mkdir()
    else:
        fake_docker["agent-server-owned"] = sid
        fake_docker["agent-server-other"] = other_sid

    assert rr.stop_sessions(REPO, log=lambda m: None) == [sid]
    rows = json.loads(registry.read_text())["sessions"]
    assert rows[sid]["role"] == "swe-agent"
    assert rows[sid]["status"] == "stopped"
    assert other_sid not in rows
    assert fake_teardown == [("tmux", sm.sanitize_tmux_name(sid))]
    if source == "workspace":
        assert workspace.is_dir()
        assert other_workspace.is_dir()


# ---- retiring persisted conversations -------------------------------------
def test_retire_conversations_clears_the_stale_agenda_for_every_session_status(
    tmp_path, monkeypatch
):
    """The bug from issue #189: a session already marked stopped can still hold
    a conversation the coadvisor would resume and act on, so it must be retired
    exactly like a live one. A session with no store, or on another repo, is
    left alone.
    """
    from sciencehands.app import conversation_state as cs

    live_ws = tmp_path / "ws_live"
    stopped_ws = tmp_path / "ws_stopped"
    for ws in (live_ws, stopped_ws):
        (ws / cs.CONVERSATIONS_DIRNAME).mkdir(parents=True)
        cs.write_state(ws / cs.CONVERSATIONS_DIRNAME, epoch=0,
                        spec_fields={"llm_model": "old-model"})
    _registry(tmp_path, monkeypatch, {
        "a": {"session_id": "sh_coadvisor_o__r", "repo": REPO, "status": "running",
              "workspace_dir": str(live_ws)},
        "b": {"session_id": "sh_cosolver_o__r__issue12", "repo": REPO,
              "status": "stopped", "workspace_dir": str(stopped_ws)},
        "c": {"session_id": "sh_crashed_o__r", "repo": REPO, "workspace_dir": ""},
        "d": {"session_id": "sh_coadvisor_o__other", "repo": "o/other",
              "workspace_dir": str(tmp_path / "ws_other")},
    })

    retired = rr.retire_conversations(REPO, log=lambda m: None)

    assert retired == ["sh_coadvisor_o__r", "sh_cosolver_o__r__issue12"]
    for ws in (live_ws, stopped_ws):
        state = cs.read_state(ws / cs.CONVERSATIONS_DIRNAME)
        assert cs.current_epoch(state) == 1
        assert state.get("spec_fields") is None  # next launch adopts the fresh spec


@pytest.fixture
def stubbed_steps(monkeypatch):
    """Neutralise every GitHub-touching step so a test can watch the wrapper."""
    def _install(**overrides):
        monkeypatch.setattr(rr, "stop_sessions", lambda *a, **k: [])
        monkeypatch.setattr(rr, "retire_conversations", lambda *a, **k: [])
        monkeypatch.setattr(rr, "_delete_discussions", lambda *a, **k: 0)
        monkeypatch.setattr(rr, "_close_prs", lambda *a, **k: 0)
        monkeypatch.setattr(rr, "_purge_issues", lambda *a, **k: (0, 0))
        monkeypatch.setattr(rr, "_wipe_default_branch", lambda *a, **k: None)
        monkeypatch.setattr(rr, "_delete_branches", lambda *a, **k: 0)
        monkeypatch.setattr(rr, "_install_scaffold", lambda *a, **k: None)
        for name, fn in overrides.items():
            monkeypatch.setattr(rr, name, fn)

    return _install


def _reset():
    return rr.reset_repo(REPO, survey_result=rr.RepoSurvey(repo=REPO), log=lambda m: None)


@pytest.mark.parametrize(
    "prior_mode", [control.RunMode.RUNNING, control.RunMode.PAUSED]
)
def test_the_repo_is_held_while_the_reset_runs_then_restored_as_found(
    fake_gh, stubbed_steps, prior_mode
):
    """Killing the sessions is not enough on its own.

    A daemon that is still polling routes the reset's own churn — issues closing,
    the new scaffolding PR — straight back into fresh sessions on a repo that is
    still being wiped. So the reset holds the repo, and afterwards puts back
    exactly what it found, per-issue overrides included: a reset must not quietly
    resume a repo the operator had paused, nor leave one held that was running.
    """
    fake_gh()
    # An absent control file already reads `running`, and writing that mode would
    # itself clear the per-issue override this test is about.
    if prior_mode is not control.RunMode.RUNNING:
        control.set_mode(REPO, prior_mode, note="operator hold")
    control.set_mode(REPO, control.RunMode.PAUSED, issue_number=7)
    seen = {}
    stubbed_steps(
        _wipe_default_branch=lambda *a, **k: seen.update(
            during=control.read_control(REPO).effective(7)
        )
    )

    _reset()

    assert seen["during"] is control.RunMode.STOPPED
    after = control.read_control(REPO)
    assert after.mode is prior_mode
    assert after.issues == {7: control.RunMode.PAUSED}


def test_a_failed_reset_keeps_a_visible_hold_that_resume_cannot_release(fake_gh, stubbed_steps):
    fake_gh()

    def _boom(*a, **k):
        raise rr.ResetError("the wipe failed")

    stubbed_steps(_wipe_default_branch=_boom)

    with pytest.raises(rr.ResetError, match="the wipe failed"):
        _reset()
    assert control.read_control(REPO).reset_hold == "failed"
    control.set_mode(REPO, control.RunMode.RUNNING)
    assert control.read_control(REPO).effective(7) is control.RunMode.STOPPED


def test_reset_preserves_newer_operator_requests(fake_gh, stubbed_steps):
    fake_gh()
    stubbed_steps(
        _wipe_default_branch=lambda *a, **k: control.set_mode(
            REPO, control.RunMode.PAUSED, issue_number=12, note="new operator request"
        )
    )
    _reset()
    state = control.read_control(REPO)
    assert state.issues[12] is control.RunMode.PAUSED
    assert state.note == "new operator request"
    assert not state.reset_hold


def test_reset_does_not_mutate_work_or_github_before_verified_teardown(fake_gh, stubbed_steps):
    calls = []
    fake_gh()
    control.spool_triggers(REPO, [{"key": "still-owned-work"}])
    def failed_stop(*args, **kwargs):
        raise RuntimeError("container liveness unknown")
    stubbed_steps(stop_sessions=failed_stop, _wipe_default_branch=lambda *a, **k: calls.append("wipe"))
    with pytest.raises(RuntimeError, match="liveness unknown"):
        _reset()
    assert calls == []
    assert control.read_control(REPO).reset_hold == "failed"
    assert control.spool_depth(REPO) == 1


def test_the_resume_record_is_cleared_so_agents_cannot_return_to_a_wiped_repo(
    fake_gh, stubbed_steps
):
    """`sciencehands resume` restarts whatever the control file stopped.

    Those sessions belong to the repo that no longer exists — their issues are
    deleted and their branches gone — so the record has to be dropped, including
    anything the daemon re-recorded while the reset held the repo.
    """
    fake_gh()
    control.record_stopped(REPO, ["sh_cosolver_o__r__issue12"])
    stubbed_steps(
        _wipe_default_branch=lambda *a, **k: control.record_stopped(
            REPO, ["sh_coadvisor_o__r"]  # the held daemon reaping on its own tick
        )
    )

    _reset()
    assert control.read_control(REPO).stopped_sessions == []


def test_stale_spooled_triggers_are_dropped_but_the_resets_own_are_kept(
    fake_gh, stubbed_steps
):
    """The spool replays on resume, so it has to be pruned — but not emptied.

    A trigger queued before the reset points at an issue the reset deletes. One
    queued *during* the reset is the reset's own doing (the scaffolding PR), and
    dropping that would leave the fresh repo with a setup PR nobody picks up.
    """
    fake_gh()
    control.spool_triggers(REPO, [{"key": "old_comment_on_issue_12"}])
    stubbed_steps(
        _install_scaffold=lambda *a, **k: control.spool_triggers(
            REPO, [{"key": "new_scaffold_pr"}]
        )
    )

    _reset()
    assert [t["key"] for t in control.drain_spool(REPO)] == ["new_scaffold_pr"]


def test_the_report_names_the_sessions_it_stopped(fake_gh, stubbed_steps):
    fake_gh()
    stubbed_steps(stop_sessions=lambda *a, **k: ["sh_coadvisor_o__r", "sh_cosolver_o__r"])
    out = rr.render_report(REPO, _reset())
    assert "sessions stopped      2" in out
    assert "[sh_coadvisor_o__r, sh_cosolver_o__r]" in out


def test_reset_repo_retires_conversations_and_reports_it(fake_gh, stubbed_steps):
    """Closes the gap from issue #189: reset-repo used to wipe GitHub while
    leaving the coadvisor's persisted agenda untouched, so it resumed and
    re-delegated work for issues the reset had just closed."""
    fake_gh()
    stubbed_steps(retire_conversations=lambda *a, **k: ["sh_coadvisor_o__r"])
    out = rr.render_report(REPO, _reset())
    assert "conversations retired 1  [sh_coadvisor_o__r]" in out


# ---- reaping containers nothing on the host can name any more --------------
def test_containers_are_found_from_the_mount_table_with_no_registry_at_all(
    tmp_path, monkeypatch, fake_docker, fake_teardown
):
    """The situation that made this necessary.

    `run_app.sh --clear-sessions` used to delete the session registry and the
    whole run root — every container.id with it — without stopping a container,
    so agent servers were left polling GitHub with nothing on the host pointing
    at them. Docker still knows: the runner bind-mounted <run root>/<session id>
    into each one, so the session id, and therefore the repo, is recoverable.
    """
    monkeypatch.setenv("SCIENCEHANDS_SESSION_REGISTRY", str(tmp_path / "gone.json"))
    fake_docker["agent-server-a7c06073-6b31"] = "sh_coadvisor_o__r_0"
    fake_docker["agent-server-f7774cee-1c2d"] = "sh_cosolver_o__r__issue320"

    assert rr.active_sessions(REPO) == []  # the registry knows nothing
    assert rr.agent_containers(REPO) == [
        "agent-server-a7c06073-6b31", "agent-server-f7774cee-1c2d"
    ]
    assert rr.reap_containers(REPO, log=lambda m: None) == [
        "agent-server-a7c06073-6b31", "agent-server-f7774cee-1c2d"
    ]
    assert [name for kind, name in fake_teardown if kind == "docker"] == [
        "agent-server-a7c06073-6b31", "agent-server-f7774cee-1c2d"
    ]


def test_containers_that_are_not_ours_to_kill_are_left_running(
    fake_docker, fake_teardown
):
    """Reaping by container-name prefix alone would kill another repo's agents,
    and a stranger's container that happens to be named the same way."""
    fake_docker["agent-server-mine"] = "sh_coadvisor_o__r_0"
    fake_docker["agent-server-other-repo"] = "sh_coadvisor_o__other_0"
    fake_docker["agent-server-not-ours"] = None  # no run-root mount
    fake_docker["postgres"] = "sh_coadvisor_o__r_0"  # not an agent server

    assert rr.reap_containers(REPO, log=lambda m: None) == ["agent-server-mine"]
    assert [name for kind, name in fake_teardown if kind == "docker"] == [
        "agent-server-mine"
    ]


@pytest.mark.parametrize(
    "session_id",
    [
        "sh_coadvisor_o__r_staging_0",  # o/r_staging
        "sh_coadvisor_o__r2_0",         # o/r2
        "sh_coadvisor_o__r_2_0",        # o/r_2
    ],
)
def test_a_repo_whose_name_merely_starts_with_this_one_is_not_reaped(
    fake_docker, fake_teardown, session_id
):
    """Attribution is anchored on the session-id grammar, not a substring test.

    Getting this wrong kills a live agent on a repo the operator never named, and
    the container is gone before anyone notices which one it was.
    """
    fake_docker["agent-server-neighbour"] = session_id
    assert rr.reap_containers(REPO, log=lambda m: None) == []
    assert fake_teardown == []


def test_the_preview_counts_the_containers_it_will_reap(tmp_path, monkeypatch, fake_docker):
    """The operator's tell that a teardown will do nothing.

    A reset that reported "sessions stopped 0" while four agent-server containers
    sat in `docker ps` was reading only the registry. The preview is where that
    disagreement has to show up, because the prompt after it is the consent.
    """
    monkeypatch.setenv("SCIENCEHANDS_SESSION_REGISTRY", str(tmp_path / "gone.json"))
    fake_docker["agent-server-a7c06073-6b31"] = "sh_coadvisor_o__r_0"
    out = rr.render_survey(rr.RepoSurvey(repo=REPO))
    assert "  agent containers 1 -> reaped first  [a7c06073]" in out
    assert "  live sessions" not in out  # honestly: no registry row claims it
    assert "anything they had not pushed is orphaned" in out


def test_the_report_names_the_containers_it_reaped(fake_gh, stubbed_steps, fake_docker,
                                                   fake_teardown):
    fake_gh()
    stubbed_steps()
    fake_docker["agent-server-a7c06073-6b31"] = "sh_coadvisor_o__r_0"
    out = rr.render_report(REPO, _reset())
    assert "containers reaped     1  [a7c06073]" in out


def test_the_report_stays_quiet_when_docker_has_nothing(fake_gh, stubbed_steps):
    fake_gh()
    stubbed_steps()
    out = rr.render_report(REPO, _reset())
    assert "containers reaped     0" in out
    assert "[" not in out.split("containers reaped")[1].split("\n")[0]


@pytest.mark.parametrize(
    "docker_bin", ["/nonexistent/docker", shutil.which("false") or "/usr/bin/false"]
)
def test_unreachable_docker_blocks_reset_observation(monkeypatch, docker_bin):
    from sciencehands.app import session_manager as sm

    monkeypatch.setattr(sm, "_docker_out", _real_docker_out)
    monkeypatch.setattr(sm, "DOCKER_BIN", docker_bin)
    with pytest.raises(RuntimeError, match="docker ps"):
        rr.agent_containers(REPO)
    with pytest.raises(RuntimeError, match="docker ps"):
        rr.reap_containers(REPO, log=lambda m: None)


# ---- issues are deleted, not closed, whenever any credential can -----------
#
# The App token cannot delete issues ("Viewer not authorized to delete"), so a reset
# used to close them instead — and closed issues stay visible to the agents. Asked
# to assign a literature-review task, the coadvisor found the pre-reset #369, saw it
# closed, and declined to create the task. 24 such issues survived one reset.


import subprocess as _sp

from sciencehands.app import reset_repo as _rr


def _cp(rc=0, err=""):
    return _sp.CompletedProcess([], rc, "", err)


def _creds(monkeypatch, *labels):
    monkeypatch.setattr(_rr, "_deletion_credentials",
                        lambda: [(label, {"WHO": label}) for label in labels])


def _issues(monkeypatch, *states):
    monkeypatch.setattr(_rr, "_gh_json", lambda args, default=None: [
        {"number": i + 1, "state": st} for i, st in enumerate(states)
    ])


def test_an_admin_credential_deletes_everything(monkeypatch):
    _creds(monkeypatch, "your gh login")
    _issues(monkeypatch, "OPEN", "CLOSED", "OPEN")
    monkeypatch.setattr(_rr, "_delete_issue", lambda repo, n, env: _cp())

    assert _rr._purge_issues("o/r", lambda m: None) == (3, 0)


def test_a_refused_credential_falls_through_to_the_next(monkeypatch):
    """The App token is refused; the operator's login works."""
    _creds(monkeypatch, "App token", "your gh login")
    _issues(monkeypatch, "OPEN", "OPEN")
    used = []

    def delete(repo, n, env):
        used.append(env["WHO"])
        if env["WHO"] == "App token":
            return _cp(1, "GraphQL: Viewer not authorized to delete (deleteIssue)")
        return _cp()

    monkeypatch.setattr(_rr, "_delete_issue", delete)
    logs = []

    assert _rr._purge_issues("o/r", logs.append) == (2, 0)
    assert used == ["App token", "your gh login", "your gh login"], (
        "probe once per credential, then reuse the one that worked"
    )
    assert any("deleting issues with your gh login" in m for m in logs)


def test_only_when_nothing_can_delete_does_it_close_and_warn_once(monkeypatch):
    _creds(monkeypatch, "App token")
    _issues(monkeypatch, "OPEN", "CLOSED", "OPEN")
    monkeypatch.setattr(_rr, "_delete_issue",
                        lambda repo, n, env: _cp(1, "Viewer not authorized to delete"))
    monkeypatch.setattr(_rr, "gh", lambda args, timeout=60: _cp())
    logs = []

    assert _rr._purge_issues("o/r", logs.append) == (0, 2), "open ones closed"
    warnings = [m for m in logs if "WARNING" in m]
    assert len(warnings) == 1, "one warning, not one per issue"
    assert "stay visible to the agents" in warnings[0], "say why it matters"


def test_a_non_permission_failure_does_not_discard_a_good_credential(monkeypatch):
    """A transient error on one issue is that issue's problem, not the login's."""
    _creds(monkeypatch, "your gh login")
    _issues(monkeypatch, "OPEN", "OPEN", "OPEN")
    results = iter([_cp(), _cp(1, "HTTP 502: Bad Gateway"), _cp()])
    monkeypatch.setattr(_rr, "_delete_issue", lambda repo, n, env: next(results))
    monkeypatch.setattr(_rr, "gh", lambda args, timeout=60: _cp())

    deleted, closed = _rr._purge_issues("o/r", lambda m: None)

    assert deleted == 2 and closed == 1, "the 502 issue is closed; the rest deleted"


def test_credentials_are_ordered_provisioning_then_operator_then_app(monkeypatch):
    monkeypatch.setenv("SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN", "prov")
    monkeypatch.setenv("GH_TOKEN", "app-ish")
    monkeypatch.setattr("sciencehands.github.load_github_token", lambda: "app")

    creds = _rr._deletion_credentials()

    assert [label for label, _ in creds] == ["provisioning token", "your gh login", "App token"]
    assert creds[0][1]["GH_TOKEN"] == "prov"
    assert "GH_TOKEN" not in creds[1][1] and "GITHUB_TOKEN" not in creds[1][1], (
        "with no token in the environment, gh falls back to the operator's own login"
    )


# ---- workflow runs ---------------------------------------------------------
class FakeActions:
    """A repo's Actions runs behind `gh api`, keyed by which token is calling.

    ``readers`` may list runs but are refused cancels and deletes; ``stuck`` run
    ids accept a cancel and keep running anyway.
    """

    def __init__(self, runs, allowed_token="admin", readers=(), stuck=(), fail_lists_after=None):
        self.runs = {r["id"]: dict(r) for r in runs}
        #: After this many successful status-filtered listings, they fail with a 502.
        self.fail_lists_after = fail_lists_after
        self.status_lists = 0
        self.allowed = allowed_token
        self.readers = set(readers) | {allowed_token}
        self.stuck = set(stuck)
        self.calls = []

    def __call__(self, args, cwd=None, timeout=30, env=None):
        self.calls.append((list(args), dict(env or {})))
        token = (env or {}).get("GH_TOKEN")
        denied = _proc(returncode=1, stderr="HTTP 403: Resource not accessible by integration")
        joined = " ".join(args)
        if "-X" not in args:
            if token not in self.readers:
                return denied
            query = dict(kv.split("=") for kv in args[-1].split("?", 1)[1].split("&"))
            if query.get("status"):
                self.status_lists += 1
                if self.fail_lists_after is not None and self.status_lists > self.fail_lists_after:
                    return _proc(returncode=1, stderr="HTTP 502: Bad Gateway")
            runs = sorted(self.runs.values(), key=lambda r: -r["id"])  # newest first
            if query.get("status"):
                runs = [r for r in runs if r["status"] == query["status"]]
            per_page, page = int(query.get("per_page", 30)), int(query.get("page", 1))
            page_runs = runs[(page - 1) * per_page: page * per_page]
            return _proc(json.dumps({"total_count": len(runs), "workflow_runs": page_runs}))
        if token != self.allowed:
            return denied
        method, path = args[args.index("-X") + 1], args[-1]
        run_id = int(path.split("/actions/runs/")[1].split("/")[0])
        if method == "POST" and (path.endswith("/cancel") or path.endswith("/force-cancel")):
            if run_id not in self.stuck:
                self.runs[run_id]["status"] = "completed"
            return _proc()
        if method == "DELETE":
            self.runs.pop(run_id)
            return _proc()
        return _proc(returncode=1, stderr=f"unexpected {joined}")


def test_workflow_runs_are_cancelled_then_deleted_with_the_admin_credential(monkeypatch):
    fake = FakeActions([
        {"id": 1, "status": "completed"},
        {"id": 2, "status": "queued"},
        {"id": 3, "status": "in_progress"},
    ])
    monkeypatch.setattr(rr, "gh", fake)
    monkeypatch.setattr(rr, "_deletion_credentials",
                        lambda: [("App token", {"GH_TOKEN": "app"}), ("provisioning token", {"GH_TOKEN": "admin"})])
    monkeypatch.setattr(rr.time, "sleep", lambda s: None)

    cancelled, deleted = rr._clear_workflow_runs(REPO, log=lambda m: None)

    assert (cancelled, deleted) == (2, 3)
    assert fake.runs == {}


def test_cancel_only_pass_leaves_the_runs_in_place(monkeypatch):
    fake = FakeActions([{"id": 1, "status": "queued"}, {"id": 2, "status": "completed"}])
    monkeypatch.setattr(rr, "gh", fake)
    monkeypatch.setattr(rr, "_deletion_credentials", lambda: [("admin", {"GH_TOKEN": "admin"})])
    monkeypatch.setattr(rr.time, "sleep", lambda s: None)

    assert rr._clear_workflow_runs(REPO, log=lambda m: None, delete=False) == (1, 0)
    assert set(fake.runs) == {1, 2}
    assert fake.runs[1]["status"] == "completed"


def test_cancel_only_pass_stops_the_reset_while_a_run_is_still_running(monkeypatch):
    """A render still running after the wait could push onto the wiped branch."""
    fake = FakeActions([{"id": 7, "status": "in_progress"}], stuck={7})
    monkeypatch.setattr(rr, "gh", fake)
    monkeypatch.setattr(rr, "_deletion_credentials", lambda: [("admin", {"GH_TOKEN": "admin"})])
    monkeypatch.setattr(rr, "RUN_CANCEL_WAIT_S", 0)

    with pytest.raises(rr.ResetError, match="still running.*ids 7"):
        rr._clear_workflow_runs(REPO, log=lambda m: None, delete=False)


def test_an_unreadable_run_list_stops_the_reset_before_the_wipe(monkeypatch):
    """A failed listing proves nothing; it must not pass for "nothing is running"."""
    fake = FakeActions([{"id": 7, "status": "in_progress"}], fail_lists_after=0)
    monkeypatch.setattr(rr, "gh", fake)
    monkeypatch.setattr(rr, "_deletion_credentials", lambda: [("admin", {"GH_TOKEN": "admin"})])

    with pytest.raises(rr.ResetError, match="could not list the repo's workflow runs before"):
        rr._clear_workflow_runs(REPO, log=lambda m: None, delete=False)


def test_a_poll_that_fails_after_cancelling_stops_the_reset(monkeypatch):
    # The first full listing (5 statuses) succeeds; every poll after the cancel fails.
    fake = FakeActions([{"id": 7, "status": "in_progress"}], fail_lists_after=5)
    monkeypatch.setattr(rr, "gh", fake)
    monkeypatch.setattr(rr, "_deletion_credentials", lambda: [("admin", {"GH_TOKEN": "admin"})])
    monkeypatch.setattr(rr, "RUN_CANCEL_WAIT_S", 0.05)
    monkeypatch.setattr(rr.time, "sleep", lambda s: None)

    with pytest.raises(rr.ResetError, match="could not list the repo's workflow runs after"):
        rr._clear_workflow_runs(REPO, log=lambda m: None, delete=False)


def test_after_the_wipe_an_unreadable_run_list_is_only_a_warning(monkeypatch):
    fake = FakeActions([{"id": 7, "status": "in_progress"}], fail_lists_after=0)
    monkeypatch.setattr(rr, "gh", fake)
    monkeypatch.setattr(rr, "_deletion_credentials", lambda: [("admin", {"GH_TOKEN": "admin"})])
    said = []

    rr._clear_workflow_runs(REPO, log=said.append)

    assert any("WARNING: could not list the repo's workflow runs" in m for m in said)


def test_a_stuck_queued_run_does_not_stop_the_reset(monkeypatch):
    """A queued run cannot push, so it is reported rather than blocking the reset."""
    fake = FakeActions([{"id": 7, "status": "queued"}], stuck={7})
    monkeypatch.setattr(rr, "gh", fake)
    monkeypatch.setattr(rr, "_deletion_credentials", lambda: [("admin", {"GH_TOKEN": "admin"})])
    monkeypatch.setattr(rr, "RUN_CANCEL_WAIT_S", 0)
    said = []

    assert rr._clear_workflow_runs(REPO, log=said.append, delete=False) == (1, 0)
    assert any("never finished cancelling" in m for m in said)


def test_an_old_queued_run_behind_a_full_page_of_finished_runs_is_cancelled(monkeypatch):
    runs = [{"id": 1, "status": "queued"}] + [
        {"id": i, "status": "completed"} for i in range(2, 152)
    ]
    fake = FakeActions(runs)
    monkeypatch.setattr(rr, "gh", fake)
    monkeypatch.setattr(rr, "_deletion_credentials", lambda: [("admin", {"GH_TOKEN": "admin"})])
    monkeypatch.setattr(rr.time, "sleep", lambda s: None)

    cancelled, deleted = rr._clear_workflow_runs(REPO, log=lambda m: None)

    assert (cancelled, deleted) == (1, 151)
    assert fake.runs == {}


def test_a_read_only_credential_falls_back_to_one_that_can_manage_runs(monkeypatch):
    fake = FakeActions([{"id": 1, "status": "queued"}, {"id": 2, "status": "completed"}],
                       readers={"reader"})
    monkeypatch.setattr(rr, "gh", fake)
    monkeypatch.setattr(rr, "_deletion_credentials",
                        lambda: [("provisioning token", {"GH_TOKEN": "reader"}),
                                 ("your gh login", {"GH_TOKEN": "admin"})])
    monkeypatch.setattr(rr.time, "sleep", lambda s: None)
    said = []

    assert rr._clear_workflow_runs(REPO, log=said.append) == (1, 2)
    assert fake.runs == {}
    assert any("provisioning token can read workflow runs but not manage them" in m for m in said)


def test_only_read_only_credentials_says_runs_cannot_be_cleared(monkeypatch):
    fake = FakeActions([{"id": 1, "status": "queued"}], allowed_token="nobody",
                       readers={"reader"})
    monkeypatch.setattr(rr, "gh", fake)
    monkeypatch.setattr(rr, "_deletion_credentials",
                        lambda: [("provisioning token", {"GH_TOKEN": "reader"})])
    said = []

    assert rr._clear_workflow_runs(REPO, log=said.append) == (0, 0)
    assert any("no available credential can cancel or delete workflow runs" in m for m in said)
    assert set(fake.runs) == {1}


def test_no_credential_for_actions_skips_runs_and_says_so(monkeypatch):
    fake = FakeActions([{"id": 1, "status": "queued"}], allowed_token="nobody")
    monkeypatch.setattr(rr, "gh", fake)
    monkeypatch.setattr(rr, "_deletion_credentials", lambda: [("App token", {"GH_TOKEN": "app"})])
    said = []

    assert rr._clear_workflow_runs(REPO, log=said.append) == (0, 0)
    assert "no available credential can manage Actions" in said[0]
    assert rr._count_workflow_runs(REPO) is None


def test_pre_wipe_pass_stops_when_all_actions_probes_are_denied(monkeypatch):
    fake = FakeActions([{"id": 1, "status": "queued"}], allowed_token="nobody")
    monkeypatch.setattr(rr, "gh", fake)
    monkeypatch.setattr(rr, "_deletion_credentials", lambda: [("App token", {"GH_TOKEN": "app"})])

    with pytest.raises(rr.ResetError, match="no credential can read the repo's workflow runs"):
        rr._clear_workflow_runs(REPO, log=lambda m: None, delete=False)


def test_a_missing_enterprise_login_is_named_not_blamed_on_the_network(monkeypatch):
    """A colleague's reset on github.nlr.gov: no admin token, gh not logged in there.

    GitHub answers 404 for a private repo the caller cannot see; that was read as
    a service failure and the error said to check connectivity.
    """
    monkeypatch.setenv("SCIENCEHANDS_GITHUB_HOST", "github.nlr.gov")
    monkeypatch.delenv("SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN", raising=False)

    def gh(args, cwd=None, timeout=30, env=None):
        if (env or {}).get("GH_TOKEN") == "app":
            return _proc(returncode=1, stderr="gh: Resource not accessible by integration (HTTP 403)")
        return _proc(returncode=1, stderr="gh: Not Found (HTTP 404)")

    monkeypatch.setattr(rr, "gh", gh)
    monkeypatch.setattr(rr, "_deletion_credentials",
                        lambda: [("your gh login", {}), ("App token", {"GH_TOKEN": "app"})])

    with pytest.raises(rr.ResetError) as err:
        rr._clear_workflow_runs(REPO, log=lambda m: None, delete=False)

    msg = str(err.value)
    assert "connectivity" not in msg and "did not answer properly" not in msg
    assert "provisioning token  not set" in msg
    assert "your gh login       cannot see the repository (not logged in to github.nlr.gov" in msg
    assert "App token           no Actions permission (expected" in msg
    assert "gh auth login --hostname github.nlr.gov" in msg
    assert "SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN" in msg


def test_gh_without_a_login_says_so(monkeypatch):
    monkeypatch.delenv("SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN", raising=False)
    monkeypatch.setattr(rr, "gh", lambda *a, **k: _proc(
        returncode=4, stderr="To get started with GitHub CLI, please run:  gh auth login"))
    monkeypatch.setattr(rr, "_deletion_credentials", lambda: [("your gh login", {})])

    with pytest.raises(rr.ResetError, match="your gh login       not logged in to github.com"):
        rr._clear_workflow_runs(REPO, log=lambda m: None, delete=False)


def test_pre_wipe_pass_stops_when_all_actions_probes_fail_transiently(monkeypatch):
    fake = FakeGh(**{"/actions/runs": _proc(returncode=1, stderr="HTTP 502: Bad Gateway")})
    monkeypatch.setattr(rr, "gh", fake)
    monkeypatch.setattr(
        rr,
        "_deletion_credentials",
        lambda: [
            ("provisioning token", {"GH_TOKEN": "provision"}),
            ("your gh login", {}),
        ],
    )

    with pytest.raises(rr.ResetError, match="GitHub did not answer properly") as err:
        rr._clear_workflow_runs(REPO, log=lambda m: None, delete=False)
    assert "HTTP 502: Bad Gateway" in str(err.value)
    assert "connectivity" in str(err.value)

    assert len(fake.ran("/actions/runs")) == 2
    assert not fake.ran("-X")


def test_the_preview_counts_runs_or_admits_it_cannot():
    known = rr.render_survey(rr.RepoSurvey(repo=REPO, workflow_runs=7, can_force_push=True))
    unknown = rr.render_survey(rr.RepoSurvey(repo=REPO, can_force_push=True))
    assert "workflow runs    7 -> cancelled if still running, then deleted" in known
    assert "unknown: no credential can read Actions, so the reset will stop" in unknown
    assert "gh auth login" in unknown  # the fix is shown before the y/N, not after
    for preview in (known, unknown):
        assert (
            "WARNING: if workflow runs cannot be verified as stopped, reset-repo exits\n"
            "early before wiping GitHub content. Agents may already have been stopped."
        ) in preview


def test_pr_only_preview_does_not_warn_about_workflow_verification():
    preview = rr.render_survey(rr.RepoSurvey(repo=REPO, can_force_push=False))
    assert "workflow runs    unchanged" in preview
    assert "if workflow runs cannot be verified as stopped" not in preview


def test_admin_credentials_reach_an_enterprise_host(monkeypatch):
    """gh ignores GH_TOKEN off github.com; the token must also be GH_ENTERPRISE_TOKEN."""
    monkeypatch.setenv("SCIENCEHANDS_GITHUB_HOST", "github.nlr.gov")
    monkeypatch.setenv("SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN", "ghp_admin")
    monkeypatch.setenv("GH_ENTERPRISE_TOKEN", "stale")
    monkeypatch.setenv("GH_TOKEN", "ghs_app")
    monkeypatch.setattr("sciencehands.github.load_github_token", lambda: "ghs_app")

    creds = dict(rr._deletion_credentials())

    assert creds["provisioning token"]["GH_ENTERPRISE_TOKEN"] == "ghp_admin"
    assert creds["provisioning token"]["GH_HOST"] == "github.nlr.gov"
    assert "GH_ENTERPRISE_TOKEN" not in creds["your gh login"]  # the stale one is dropped
    assert creds["your gh login"]["GH_HOST"] == "github.nlr.gov"
    assert creds["App token"]["GH_ENTERPRISE_TOKEN"] == "ghs_app"


def test_admin_credentials_on_github_com_are_unchanged(monkeypatch):
    monkeypatch.delenv("SCIENCEHANDS_GITHUB_HOST", raising=False)
    monkeypatch.delenv("GH_HOST", raising=False)
    monkeypatch.setenv("SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN", "ghp_admin")
    monkeypatch.setattr("sciencehands.github.load_github_token", lambda: "ghs_app")

    creds = dict(rr._deletion_credentials())

    assert creds["provisioning token"]["GH_TOKEN"] == "ghp_admin"
    assert not any("GH_HOST" in env or "GH_ENTERPRISE_TOKEN" in env for env in creds.values())
