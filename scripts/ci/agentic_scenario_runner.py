#!/usr/bin/env python3
"""Run one deterministic integration-harness scenario for GitHub Actions.

This script is called by the reusable workflow job for each matrix scenario.
It performs setup, executes the requested scenario path, records assertions,
optionally cleans up created PRs, and writes machine/human-readable artifacts
for the Actions UI:
  - summary.json (structured)
  - summary.md   (job summary markdown)

"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests

from sciencehands.github_host import api_base
from sciencehands.tools.communication import async_delegate_tool
from sciencehands.tools.team_management import (
    post_team_discussion_comment,
    submit_team_roster_and_plan_update,
)


SCENARIOS = {
    "add-team-members",
    "delete-team-members",
    "add-task-and-replan",
    "delete-task-and-replan",
    "edit-team-member-characteristics",
    "edit-existing-plan",
    "delegate-task-to-agent-role",
}


@dataclass
class AssertionRecord:
    name: str
    passed: bool
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "passed": self.passed, "detail": self.detail}


def _run(cmd: list[str], *, cwd: str | None = None, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    # Uniform command runner so every shell call behaves the same way and
    # always returns stdout/stderr for assertion/reporting.
    return subprocess.run(
        cmd,
        cwd=cwd,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def _default_branch(repo_slug: str, token: str) -> str:
    # The harness always compares/branches against the repo default branch.
    env = {**os.environ, "GH_TOKEN": token, "GITHUB_TOKEN": token}
    cp = _run(
        ["gh", "repo", "view", repo_slug, "--json", "defaultBranchRef", "-q", ".defaultBranchRef.name"],
        timeout=60,
    )
    branch = (cp.stdout or "").strip()
    if cp.returncode != 0 or not branch:
        raise RuntimeError(f"could not resolve default branch: {cp.stderr.strip()}")
    return branch


def _clone(repo_slug: str, token: str) -> tuple[str, Path]:
    # Use a temporary clone so each scenario run is isolated and disposable.
    tmp = tempfile.mkdtemp(prefix="sciencehands-agentic-")
    repo_dir = Path(tmp) / repo_slug.split("/", 1)[1]
    auth_url = f"https://x-access-token:{token}@github.com/{repo_slug}.git"
    cp = _run(["git", "clone", "--quiet", auth_url, str(repo_dir)], timeout=180)
    if cp.returncode != 0:
        shutil.rmtree(tmp, ignore_errors=True)
        raise RuntimeError(f"git clone failed: {cp.stderr.strip()}")
    return tmp, repo_dir


def _read_from_branch(repo_dir: Path, branch: str, relpath: str) -> str | None:
    cp = _run(["git", "-C", str(repo_dir), "show", f"{branch}:{relpath}"], timeout=60)
    if cp.returncode != 0:
        return None
    return cp.stdout


def _seed_team() -> list[dict[str, Any]]:
    # Fallback fixture used when team files do not exist in the target repo.
    return [
        {
            "id": "coadvisor",
            "name": "ScienceHands Coadvisor",
            "role": "Coadvisor",
            "personType": "AI",
            "advisorId": "",
            "characteristics": "Coordinator",
            "plan": {"githubIssues": ""},
        },
        {
            "id": "harness-member-1",
            "name": "Harness Member One",
            "role": "Research Engineer",
            "personType": "Human",
            "advisorId": "coadvisor",
            "characteristics": "Baseline",
            "plan": {"githubIssues": "#1"},
        },
    ]


def _seed_plan() -> str:
    return (
        "# Team Plan\n\n"
        "## Baseline\n"
        "- Maintain deterministic staging fixtures.\n"
    )


def _load_team_and_plan(repo_dir: Path, default_branch: str) -> tuple[list[dict[str, Any]], str]:
    team_text = _read_from_branch(repo_dir, default_branch, "team.json")
    plan_text = _read_from_branch(repo_dir, default_branch, "team_plan.md")
    team = _seed_team()
    if team_text:
        try:
            loaded = json.loads(team_text)
            if isinstance(loaded, list) and loaded:
                team = loaded
        except json.JSONDecodeError:
            pass
    plan = plan_text if plan_text else _seed_plan()
    return team, plan


def _scenario_mutation(scenario: str, team: list[dict[str, Any]], team_plan_md: str) -> tuple[list[dict[str, Any]], str, str]:
    # Deterministic scenario contract:
    # given baseline team/team_plan, return mutated team/team_plan + summary text.
    updated = json.loads(json.dumps(team))
    ts = int(time.time())
    if scenario == "add-team-members":
        updated.append(
            {
                "id": f"harness-added-human-{ts}",
                "name": "Harness Added Human",
                "role": "Scientist",
                "personType": "Human",
                "advisorId": "coadvisor",
                "characteristics": "Added by workflow harness",
                "plan": {"githubIssues": ""},
            }
        )
        updated.append(
            {
                "id": f"harness-added-ai-{ts}",
                "name": "Harness Added AI",
                "role": "Agent Role",
                "personType": "AI",
                "identity_class": "data_analysis_agent",
                "advisorId": "coadvisor",
                "characteristics": "Added by workflow harness",
                "plan": {"githubIssues": ""},
            }
        )
        return updated, team_plan_md + f"\n- Added harness members at {ts}.\n", "add members and re-plan"
    if scenario == "delete-team-members":
        filtered = [m for m in updated if not str(m.get("id", "")).startswith("harness-added-")]
        return filtered, team_plan_md + f"\n- Removed harness-added members at {ts}.\n", "delete members and unassign tasks"
    if scenario == "add-task-and-replan":
        if updated:
            plan = dict(updated[0].get("plan") or {})
            existing = str(plan.get("githubIssues") or "")
            plan["githubIssues"] = ",".join([x for x in [existing, "#99999"] if x]).strip(",")
            updated[0]["plan"] = plan
        return updated, team_plan_md + "\n## Added Task\n- Added deterministic harness task.\n", "add task and re-plan"
    if scenario == "delete-task-and-replan":
        for m in updated:
            plan = dict(m.get("plan") or {})
            issues = [x.strip() for x in str(plan.get("githubIssues") or "").split(",") if x.strip()]
            issues = [x for x in issues if x != "#99999"]
            plan["githubIssues"] = ", ".join(issues)
            m["plan"] = plan
        return updated, team_plan_md.replace("#99999", "") + "\n## Task Cleanup\n- Removed deterministic harness task.\n", "delete task and re-plan"
    if scenario == "edit-team-member-characteristics":
        for m in updated:
            if m.get("id") != "coadvisor":
                m["characteristics"] = "Edited by harness workflow"
                m["role"] = f"{m.get('role', 'Contributor')} (Edited)"
                break
        return updated, team_plan_md + "\n- Edited member characteristics.\n", "edit existing team member"
    if scenario == "edit-existing-plan":
        return updated, team_plan_md + "\n## Plan Edit\n- Adjusted ordering and milestones for deterministic test.\n", "edit existing plan"
    raise RuntimeError(f"unsupported scenario for roster mutation: {scenario}")


def _extract_pr_number(pr_url: str) -> str | None:
    m = re.search(r"/pull/(\d+)", pr_url)
    return m.group(1) if m else None


def _tail_text(text: str, *, max_lines: int = 80, max_chars: int = 12000) -> str:
    lines = text.splitlines()
    clipped = "\n".join(lines[-max_lines:]).strip()
    if len(clipped) <= max_chars:
        return clipped
    return clipped[-max_chars:]


def _first_nonempty_line(text: str) -> str:
    for line in text.splitlines():
        candidate = line.strip()
        if candidate:
            return candidate
    return ""


def _tool_result_detail(result: dict[str, Any]) -> str:
    message = str(result.get("message") or "").strip()
    if message:
        return message

    awaiting = result.get("awaiting")
    if not isinstance(awaiting, dict):
        if result.get("success") is False:
            return "tool failed without diagnostic details"
        return ""

    error = str(awaiting.get("error") or "").strip()
    failed_step = str(awaiting.get("failed_step") or "").strip()
    suggestion = str(awaiting.get("suggestion") or "").strip()
    detail = error
    if failed_step and failed_step not in error:
        detail = f"{failed_step}: {detail}" if detail else failed_step
    if suggestion:
        detail = f"{detail} Suggestion: {suggestion}".strip()
    if detail or result.get("success") is not False:
        return detail
    return "tool failed without diagnostic details"


def _write_debug_artifact(out_dir: Path, name: str, content: str) -> str:
    path = out_dir / name
    path.write_text(content, encoding="utf-8")
    return name


def _runtime_probe(repo_slug: str, token: str, out_dir: Path) -> tuple[AssertionRecord, dict[str, Any]]:
    # Exercises the production entry path (`python -m sciencehands.app.app`)
    # in dry-run mode so semantics stay aligned with runtime wiring.
    env = {**os.environ, "GH_TOKEN": token, "GITHUB_TOKEN": token}
    state = tempfile.NamedTemporaryFile(prefix="sciencehands-state-", suffix=".json", delete=False)
    state_path = state.name
    state.close()
    cmd = [
        "python",
        "-m",
        "sciencehands.app.app",
        "--repo",
        repo_slug,
        "--interval",
        "2",
        "--state",
        state_path,
        "--dry-run",
        "--backfill",
    ]
    meta: dict[str, Any] = {
        "cmd": " ".join(cmd),
        "state_path": state_path,
    }
    try:
        cp = subprocess.run(
            cmd,
            env=env,
            capture_output=True,
            text=True,
            timeout=12,
            check=False,
        )
        stdio_blob = (
            f"$ {' '.join(cmd)}\n"
            f"exit_code={cp.returncode}\n\n"
            "--- STDOUT ---\n"
            f"{cp.stdout or ''}\n\n"
            "--- STDERR ---\n"
            f"{cp.stderr or ''}\n"
        )
        log_file = _write_debug_artifact(out_dir, "runtime_probe.log", stdio_blob)
        meta["log_file"] = log_file

        if cp.returncode == 0:
            return AssertionRecord("runtime-path", True, "runtime exited cleanly"), meta

        raw_error = (cp.stderr or cp.stdout or "").strip()
        excerpt = _tail_text(raw_error)
        excerpt_file = _write_debug_artifact(out_dir, "runtime_probe_excerpt.txt", excerpt + "\n")
        meta["excerpt_file"] = excerpt_file
        meta["excerpt"] = excerpt

        headline = _first_nonempty_line(raw_error) or "runtime probe failed"
        detail = (
            f"runtime exited rc={cp.returncode}; {headline}. "
            f"See {log_file} and {excerpt_file}."
        )
        return AssertionRecord("runtime-path", False, detail), meta
    except subprocess.TimeoutExpired:
        meta["timeout_seconds"] = 12
        return AssertionRecord("runtime-path", True, "runtime path exercised via timeout probe"), meta
    finally:
        Path(state_path).unlink(missing_ok=True)


def _post_surface_marker(
    target_surface: str,
    repo_slug: str,
    target_number: str,
    repo_dir: Path,
    marker: str,
    token: str,
    *,
    dry_run: bool = False,
) -> tuple[bool, str, int | None]:
    # Lightweight side-effect marker proving the chosen surface path executed:
    # issue/pr comment via REST, discussion comment via GraphQL tool.
    # In dry-run mode, avoid posting comments to prevent hitting GitHub's
    # per-issue comment cap on long-lived staging issues.
    if target_surface not in {"issue", "pr", "discussion"}:
        return False, f"unknown target surface {target_surface}", None
    if dry_run:
        target = f"{target_surface} #{target_number}" if target_surface in {"issue", "pr"} else "discussion"
        return True, f"dry-run: would post marker to {target}", None

    owner, repo = repo_slug.split("/", 1)
    if target_surface in {"issue", "pr"}:
        url = f"{api_base()}/repos/{owner}/{repo}/issues/{int(target_number)}/comments"
        try:
            resp = requests.post(
                url,
                json={"body": marker},
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                    "User-Agent": "sciencehands-agentic-scenario-runner",
                },
                timeout=30,
            )
            if resp.status_code not in (200, 201):
                raise RuntimeError(
                    f"GitHub POST /repos/{owner}/{repo}/issues/{int(target_number)}/comments "
                    f"failed: {resp.status_code} {resp.text}"
                )
            comment_id = resp.json().get("id")
            return (
                True,
                f"posted marker to {target_surface} #{target_number}",
                int(comment_id) if isinstance(comment_id, int) else None,
            )
        except Exception as exc:
            return False, f"failed marker post to {target_surface}: {exc}", None
    os.environ["SCIENCEHANDS_REPO_DIR"] = str(repo_dir)
    result = post_team_discussion_comment({"body": marker})
    return bool(result.get("success")), str(result.get("message") or ""), None


def _delete_issue_comment(repo_slug: str, comment_id: int, token: str) -> str:
    url = f"{api_base()}/repos/{repo_slug}/issues/comments/{comment_id}"
    try:
        resp = requests.delete(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "User-Agent": "sciencehands-agentic-scenario-runner",
            },
            timeout=30,
        )
        return f"cleanup comment {comment_id}: status={resp.status_code}"
    except Exception as exc:
        return f"cleanup comment {comment_id}: error={exc}"


def _run_delegate_scenario(
    repo_slug: str,
    target_number: str,
    dry_run: bool,
    out_dir: Path,
) -> tuple[list[AssertionRecord], dict[str, Any]]:
    # Delegation scenario is asserted by outbox side effects from async_delegate_tool.
    # Use a writable directory under out_dir so this works outside Docker (e.g. GitHub
    # Actions host runners where /workspace does not exist).
    assertions: list[AssertionRecord] = []
    details: dict[str, Any] = {}
    issue_url = f"https://github.com/{repo_slug}/issues/{target_number}"
    outbox = out_dir / "outbox"
    outbox.mkdir(parents=True, exist_ok=True)
    os.environ["SCIENCEHANDS_OUTBOX_DIR"] = str(outbox)
    before = {p.name for p in outbox.glob("action_*.json")}
    if dry_run:
        assertions.append(
            AssertionRecord(
                "delegate-dry-run",
                True,
                f"would delegate task to issue {issue_url}",
            )
        )
        return assertions, details
    result = async_delegate_tool(
        {
            "task_description": "Execute deterministic staging harness delegation task.",
            "repo": repo_slug,
            "issue_url": issue_url,
        }
    )
    after = {p.name for p in outbox.glob("action_*.json")}
    created = sorted(after - before)
    assertions.append(
        AssertionRecord(
            "delegate-tool-success",
            bool(result.get("success")),
            str(result.get("message") or ""),
        )
    )
    assertions.append(
        AssertionRecord(
            "delegate-outbox-side-effect",
            bool(created),
            f"created outbox files: {created}",
        )
    )
    details["outbox_files"] = created
    return assertions, details


def main() -> int:
    # Inputs are passed from workflow YAML (`with:` / matrix values).
    parser = argparse.ArgumentParser()
    parser.add_argument("--scenario", required=True)
    parser.add_argument("--target-surface", required=True, choices=["issue", "pr", "discussion"])
    parser.add_argument("--dry-run", required=True)
    parser.add_argument("--staging-repo", required=True)
    parser.add_argument("--staging-target-number", required=True)
    parser.add_argument("--staging-discussion-target", default="")
    parser.add_argument("--cleanup-mode", default="always")
    parser.add_argument("--output-dir", required=True)
    args = parser.parse_args()

    scenario = args.scenario.strip()
    if scenario not in SCENARIOS:
        raise RuntimeError(f"unsupported scenario: {scenario}")

    dry_run = str(args.dry_run).lower() in {"1", "true", "yes", "y"}
    token = (os.getenv("GH_TOKEN") or os.getenv("GITHUB_TOKEN") or "").strip()
    if not token:
        raise RuntimeError("GH_TOKEN or GITHUB_TOKEN is required")

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    assertions: list[AssertionRecord] = []
    cleanup_logs: list[str] = []
    created_prs: list[str] = []
    created_comment_ids: list[int] = []
    extra: dict[str, Any] = {}
    tmp_dir: str | None = None
    status = "passed"
    failure_message = ""

    try:
        # Phase 1: common setup for every scenario.
        runtime_assertion, runtime_meta = _runtime_probe(args.staging_repo, token, out_dir)
        assertions.append(runtime_assertion)
        extra["runtime_probe"] = runtime_meta

        tmp_dir, repo_dir = _clone(args.staging_repo, token)
        os.environ["SCIENCEHANDS_REPO_DIR"] = str(repo_dir)
        os.environ["GH_TOKEN"] = token
        os.environ["GITHUB_TOKEN"] = token
        default_branch = _default_branch(args.staging_repo, token)

        if scenario == "delegate-task-to-agent-role":
            # Phase 2a: delegation path (tool + outbox assertions).
            delegate_assertions, delegate_extra = _run_delegate_scenario(
                args.staging_repo,
                args.staging_target_number,
                dry_run,
                out_dir,
            )
            assertions.extend(delegate_assertions)
            extra.update(delegate_extra)
        else:
            # Phase 2b: roster/plan mutation path through existing team tooling.
            revision = _run(["git", "-C", str(repo_dir), "rev-parse", "--verify", default_branch])
            if revision.returncode != 0:
                raise RuntimeError(f"could not resolve team update base: {revision.stderr.strip()}")
            base_commit = revision.stdout.strip()
            team, team_plan_md = _load_team_and_plan(repo_dir, base_commit)
            mutated_team, mutated_plan, change_summary = _scenario_mutation(scenario, team, team_plan_md)
            if dry_run:
                assertions.append(
                    AssertionRecord(
                        "mutation-plan-generated",
                        True,
                        f"prepared deterministic mutation for scenario '{scenario}'",
                    )
                )
            else:
                result = submit_team_roster_and_plan_update(
                    {
                        "team_json": mutated_team,
                        "team_plan_md": mutated_plan,
                        "change_summary": f"harness/{scenario}: {change_summary}",
                        "base_commit": base_commit,
                    }
                )
                success = bool(result.get("success"))
                message = _tool_result_detail(result)
                assertions.append(AssertionRecord("team-update-tool", success, message))
                m = re.search(r"https://github\.com/[^\s]+/pull/\d+", message)
                if m:
                    created_prs.append(m.group(0))

        marker = (
            f"[sciencehands-agentic] scenario={scenario} "
            f"surface={args.target_surface} dry_run={str(dry_run).lower()}"
        )
        posted, detail, comment_id = _post_surface_marker(
            args.target_surface,
            args.staging_repo,
            args.staging_target_number,
            repo_dir,
            marker,
            token,
            dry_run=dry_run,
        )
        if comment_id is not None:
            created_comment_ids.append(comment_id)
        assertions.append(AssertionRecord("surface-marker", posted, detail))
    except Exception as exc:
        status = "failed"
        failure_message = str(exc)
        trace = traceback.format_exc()
        trace_file = _write_debug_artifact(out_dir, "runner_exception_traceback.txt", trace)
        assertions.append(
            AssertionRecord(
                "runner-exception",
                False,
                f"{exc} (see {trace_file})",
            )
        )
    finally:
        # Phase 3: deterministic teardown policy based on cleanup_mode.
        has_failures = status != "passed" or any(not a.passed for a in assertions)
        should_cleanup = (
            args.cleanup_mode == "always"
            or (args.cleanup_mode == "on-failure" and has_failures)
        )
        if should_cleanup:
            for comment_id in created_comment_ids:
                cleanup_logs.append(
                    _delete_issue_comment(args.staging_repo, comment_id, token)
                )
            for pr_url in created_prs:
                pr_number = _extract_pr_number(pr_url)
                if not pr_number:
                    continue
                cp = _run(
                    [
                        "gh",
                        "pr",
                        "close",
                        pr_number,
                        "--repo",
                        args.staging_repo,
                        "--delete-branch",
                        "--comment",
                        "Automated cleanup from ScienceHands agentic scenario harness.",
                    ],
                    timeout=120,
                )
                cleanup_logs.append(
                    f"cleanup PR #{pr_number}: rc={cp.returncode} {(cp.stderr or cp.stdout).strip()[:240]}"
                )
        if tmp_dir:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    all_passed = all(a.passed for a in assertions)
    if status == "passed" and not all_passed:
        status = "failed"

    summary = {
        "status": status,
        "scenario": scenario,
        "target_surface": args.target_surface,
        "staging_repo": args.staging_repo,
        "dry_run": dry_run,
        "cleanup_mode": args.cleanup_mode,
        "created_prs": created_prs,
        "assertions": [a.to_dict() for a in assertions],
        "cleanup_logs": cleanup_logs,
        "failure_message": failure_message,
        "extra": extra,
    }

    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")

    md_lines = [
        f"## ScienceHands agentic scenario: `{scenario}`",
        "",
        f"- **Status:** `{status}`",
        f"- **Target surface:** `{args.target_surface}`",
        f"- **Staging repo:** `{args.staging_repo}`",
        f"- **Dry run:** `{str(dry_run).lower()}`",
        "",
        "### Assertions",
    ]
    for a in assertions:
        icon = "✅" if a.passed else "❌"
        md_lines.append(f"- {icon} **{a.name}**: {a.detail}")

    runtime_probe_meta = extra.get("runtime_probe") if isinstance(extra, dict) else None
    runtime_excerpt = ""
    if isinstance(runtime_probe_meta, dict):
        runtime_excerpt = str(runtime_probe_meta.get("excerpt") or "")
    if runtime_excerpt:
        md_lines.append("")
        md_lines.append("### Runtime Probe Excerpt")
        md_lines.append("```text")
        md_lines.append(runtime_excerpt)
        md_lines.append("```")

    debug_files: list[str] = []
    for candidate in [
        "summary.json",
        "summary.md",
        "runtime_probe.log",
        "runtime_probe_excerpt.txt",
        "runner_exception_traceback.txt",
    ]:
        if (out_dir / candidate).exists():
            debug_files.append(candidate)
    if debug_files:
        md_lines.append("")
        md_lines.append("### Debug Artifacts")
        for name in debug_files:
            md_lines.append(f"- `{name}`")

    if cleanup_logs:
        md_lines.append("")
        md_lines.append("### Cleanup")
        for line in cleanup_logs:
            md_lines.append(f"- {line}")
    if failure_message:
        md_lines.append("")
        md_lines.append("### Failure")
        md_lines.append(f"- {failure_message}")

    (out_dir / "summary.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    return 0 if status == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
