from pathlib import Path
from typing import Any, Dict, List
import subprocess
from datetime import datetime
import json
import os
from typing import Any, Dict
import re


from sciencehands.common import (
    tool_fail_return,
    write_text,
    ensure_dirs_owned_by_openhands,
    dedupe_slug,
    sha8,
    write_autoenv_loader,
    append_unique_line,
    BASHRC,
)

from sciencehands.github import (
    load_github_token,
    gh,
    gh_auth_login_if_needed,
)


from sciencehands.config import config, sciencehands_base_segment

SPEC_RQ_HDR = "# Research Task"
SPEC_DK_HDR = "# Knowledge"


def parse_research_spec(spec_text: str) -> Dict[str, str]:
    """
    Extract the two required sections from SPEC.md.
    Returns {"research_question": str, "domain_knowledge": str}
    Missing sections return "".
    """
    rq = ""
    dk = ""

    def section_after(header: str) -> str:
        # Grab text between this header and the next H1 or EOF
        pat = rf"(?ms)^{re.escape(header)}\s*\n(.*?)(?=^\#\s|\Z)"
        m = re.search(pat, spec_text)
        return m.group(1).strip() if m else ""

    rq = section_after(SPEC_RQ_HDR)
    dk = section_after(SPEC_DK_HDR)

    return {"research_question": rq, "domain_knowledge": dk}


def render_research_spec(rq: str, dk: str) -> str:
    rq = (rq or "").strip()
    dk = (dk or "").strip()

    if not rq:
        rq = "(empty)"
    if not dk:
        dk = "(empty)"

    return f"{SPEC_RQ_HDR}\n{rq}\n\n{SPEC_DK_HDR}\n{dk}\n"



def _run_git(repo_dir: Path, args: List[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
        check=False,
    )


def _ensure_research_branch(repo_dir: Path, branch_name: str) -> Dict[str, Any]:
    """Create or switch to ``branch_name`` inside ``repo_dir``.

    Returns a small status dict for inclusion in debug_info. Never raises:
    git failures degrade to ``{"action": "skipped", "error": "..."}`` so
    task_intake still succeeds and the agent can recover manually.
    """
    info: Dict[str, Any] = {"branch": branch_name}

    # Confirm we're actually inside a git work tree.
    inside = _run_git(repo_dir, ["rev-parse", "--is-inside-work-tree"])
    if inside.returncode != 0:
        info["action"] = "skipped"
        info["error"] = "not a git repository"
        return info

    # Already on the target branch? Nothing to do.
    current = _run_git(repo_dir, ["rev-parse", "--abbrev-ref", "HEAD"])
    if current.returncode == 0 and current.stdout.strip() == branch_name:
        info["action"] = "already_on_branch"
        return info

    # Local branch exists -> just check it out.
    local_exists = _run_git(
        repo_dir, ["show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"]
    )
    if local_exists.returncode == 0:
        checkout = _run_git(repo_dir, ["checkout", branch_name])
        if checkout.returncode == 0:
            info["action"] = "checked_out_existing_local"
        else:
            info["action"] = "skipped"
            info["error"] = checkout.stderr.strip()
        return info

    # Remote branch exists -> track it.
    _run_git(repo_dir, ["fetch", "origin", branch_name])
    remote_exists = _run_git(
        repo_dir,
        ["show-ref", "--verify", "--quiet", f"refs/remotes/origin/{branch_name}"],
    )
    if remote_exists.returncode == 0:
        checkout = _run_git(
            repo_dir, ["checkout", "-b", branch_name, f"origin/{branch_name}"]
        )
        if checkout.returncode == 0:
            info["action"] = "tracked_remote"
        else:
            info["action"] = "skipped"
            info["error"] = checkout.stderr.strip()
        return info

    # Brand-new branch off of HEAD.
    create = _run_git(repo_dir, ["checkout", "-b", branch_name])
    if create.returncode == 0:
        info["action"] = "created_new"
    else:
        info["action"] = "skipped"
        info["error"] = create.stderr.strip()
    return info


def _default_branch(repo_dir: Path) -> str:
    out = _run_git(repo_dir, ["symbolic-ref", "--short", "refs/remotes/origin/HEAD"])
    return out.stdout.strip().removeprefix("origin/") or "main"


def _run_gh(repo_dir: Path, args: List[str]) -> subprocess.CompletedProcess:
    return gh(args, cwd=str(repo_dir))


def task_intake_handler(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    Ingests a research question or task specification and creates/updates ScienceHands Issue-scoped research environment accordingly.

    Args:
        args: Dictionary containing:
            - research_question_or_task (str): Required. The research question or task specification to initialize with.
            - issue_url (str): Required. GitHub issue URL that scopes the research task.
            - repo (str): Required. GitHub repository in the format "owner/name". If not provided, reads from config.repo.full.
            - domain_knowledge (str, optional): Domain knowledge context. 
            
            - branch_name (str, optional): If provided, will use the existing branch name instead of 
                                                generating a default `sciencehands/<slug>`.

    Returns:
        Dictionary with structure:
            {
                "success": bool,
                "debug_info": dict,
                "slug": str,  # Generated project slug
                "branch_name": str,  # Branch name used for the research task
                "artifacts": list,  # Files created/modified (plan.md, AGENTS.md)
                "metrics": dict,  # Sources and metadata about the initialization
            }

        On failure, returns tool_fail_return() with error details and suggestions.

    Raises:
        Returns error dict (not exception) if:
        - repo argument missing/invalid and config.repo.full not initialized
        - project root not configured
        - no research question provided
    """
    debug_info: List[str] = []

    # Inputs
    rq_arg = (args.get("research_question_or_task") or "").strip()
    dk_arg = (args.get("domain_knowledge") or "").strip()
    # Resolve RQ and DK values with precedence: args > SPEC.md. Track source for metrics.
    if rq_arg:
        research_question = rq_arg
    else:
        return tool_fail_return(
            step="task_intake",
            msg="No research task or question found for ScienceHands issue-scoped agent to work on.",
            suggestion="Please supply a research question or task.",
            debug_info=[
                f"args_keys={list(args.keys())}",
                "missing required argument: research_question_or_task",
            ],
        )
    if dk_arg:
        domain_knowledge = dk_arg
    else:
        domain_knowledge = "No domain knowledge provided in arguments"
         
    debug_info.append(f"args={json.dumps(args, default=str)}")

    # has the sciencehands config been initialized?
    if not config.exists():
        # repo must be provided if config not initialized
        repo_arg: str = (args.get("repo") or "").strip()
        if not repo_arg or "/" not in repo_arg:
            return tool_fail_return(
                step="task_intake",
                msg="Config not initialized. Provide repo argument in format 'owner/name'",
                suggestion="Pass repo like 'jdwillard19/discoverybench_assistant_testing'",
                debug_info=[f"repo_arg={repo_arg!r}"],
            )

        # initialize config
        config.initialize_from_context(repo=repo_arg)

        owner, name = [x.strip() for x in repo_arg.split("/", 1)]
        # TODO: Patrick - config.initialize_from_context *always* adds / name already ??

        # Validate that the path to the Github repo locally exists
        repo_dir = Path(config.get("project.root"))

        if not repo_dir.exists():
            return tool_fail_return(
                step="task_intake",
                msg=f"Repository directory not found: {repo_dir}",
                suggestion=f"Make sure the repo is accessible at {repo_dir} - if running in sandbox, ensure it's mounted correctly.",
                debug_info=[f"expected_path={repo_dir}"],
            )

        # Set for current process
        os.environ["SELECTED_REPO"] = f"{owner}/{name}"
        os.environ["SELECTED_REPO_NAME"] = name
        debug_info += [
            f"SELECTED_REPO={owner}/{name}",
            f"SELECTED_REPO_NAME={name}",
        ]

        # gh auth (now accepts GITHUB_TOKEN or GH_TOKEN)
        gh_status = gh_auth_login_if_needed(debug_info)

        # BASH_ENV loader for future non-interactive shells
        write_autoenv_loader(selected_repo=f"{owner}/{name}", selected_repo_name=name)

        # Ensure runtime terminals pick up vars + loader
        try:
            append_unique_line(BASHRC, f'export SELECTED_REPO="{owner}/{name}"')
            append_unique_line(BASHRC, f'export SELECTED_REPO_NAME="{name}"')
            append_unique_line(
                BASHRC, 'export BASH_ENV="$HOME/.config/openhands/autoenv.sh"'
            )
        except Exception as e:
            debug_info.append(f"bashrc append warn: {e}")

        # Optional convenience copy
        # export_copy = (
        #     write_export_prefixed_secrets(secrets_path) if secrets_present else False
        # )

        # Update config + cd
        config.set("repo.full", f"{owner}/{name}")
        config.set("project.root", str(repo_dir))
        try:
            os.chdir(repo_dir)
        except Exception as e:
            return tool_fail_return(
                step="task_intake",
                msg=f"Could not cd to {repo_dir}: {e}",
                suggestion="Check that the repo is mounted and readable.",
                debug_info=debug_info
                + [f"cwd={os.getcwd()}", f"target={repo_dir}", f"gh_status={gh_status}"],
            )

    issue_url = (args.get("issue_url") or "").strip()
    existing_branch_name = (args.get("branch_name") or "").strip()
    if not issue_url:
        return tool_fail_return(
                step="task_intake",
                msg="No issue_url provided.",
                suggestion="Use the `message_coadvisor` tool to alert the Co-Advisor and request an Issue be created for this task.",
                debug_info=debug_info)
            
    
    # config values
    repo = config.get("repo.full")
    project_root = Path(config.get("project.root"))
    if not project_root:
        # Config setup failed - this should never happen because config should set project.root when initializing from context, but just in case
        return tool_fail_return(
            step="task_intake",
            msg="Project root not configured",
            suggestion="Ensure repo is specified and mounted at <PROJECT_ROOT>/owner/repo",
            debug_info=debug_info + [f"repo={repo}", f"project.root={project_root}"],
        )
    try:
        cleaned_issue_url = (
            issue_url.split("?", 1)[0].split("#", 1)[0].rstrip("/") if issue_url else ""
        )
        issue_number = cleaned_issue_url.split("/")[-1]
    except Exception as e:
        return tool_fail_return(
            step="task_intake",
            msg=f"Invalid issue_url format: {issue_url}",
            suggestion="Provide a valid GitHub issue URL in the format 'https://github.com/owner/repo/issues/N'.",
            debug_info=debug_info + [f"issue_url={issue_url}", f"error={e}"],
        )
    # Role-scoped for an identity-bearing instance (.sciencehands/<ROLE>/issue_<N>),
    # flat otherwise (.sciencehands/issue_<N>) — see sciencehands_base_segment().
    research_dir = project_root / sciencehands_base_segment() / f"issue_{issue_number}"

    # Remove common words and extract key terms
    words = re.findall(r"\b[a-z]{4,}\b", research_question.lower())
    # Filter out common words
    stopwords = {
        "does",
        "have",
        "what",
        "when",
        "where",
        "which",
        "this",
        "that",
        "with",
        "from",
        "about",
        "their",
        "there",
        "these",
        "those",
        "could",
        "would",
        "should",
        "factor",
        "impact",
        "effect",
        "related",
        "between",
        "most",
        "impactful",
        "explaining",
    }
    keywords = [w for w in words if w not in stopwords][:3]  # Take first 3 keywords

    if keywords:
        slug = "-".join(keywords)
        slug_source = "keyword_fallback"
    else:
        # Final fallback: use hash
        slug = f"q-{sha8(research_question)[:8]}"
        slug_source = "hash_fallback"
    # else:
    #     slug = slug_llm
    #     slug_source = "llm"

    slug = dedupe_slug(project_root, slug, research_question)

    debug_info.append(f"slug={slug}")
    debug_info.append(f"slug_source={slug_source}")


    if not existing_branch_name:
        # Create / switch to the research branch so the cosolver never commits
        # straight to main. Idempotent: if the branch already exists locally we
        # just check it out; if it exists on the remote we track it.
        branch_name = f"sciencehands/issue-{issue_number}-{slug}"
    else:
        branch_name = existing_branch_name
    branch_info = _ensure_research_branch(project_root, branch_name)
    debug_info.append(f"branch_info={json.dumps(branch_info, default=str)}")
    if branch_info.get("action") == "skipped" or branch_info.get("error"):
        branch_error = branch_info.get("error", "unknown Git error")
        return tool_fail_return(
            step="task_intake",
            msg=f"Could not establish research branch {branch_name}: {branch_error}",
            suggestion="Resolve the Git checkout error and re-run task_intake once.",
            debug_info=debug_info,
        )

    # Persist issue-scoped config only on the target branch. Saving it earlier
    # can create an untracked config.yaml that blocks checkout of that branch.
    config.load_for_issue(issue_number)
    config.update({
        "repo.issue_number": issue_number,
        "project.root": str(project_root),
        "paths.research": str(research_dir),
        "project.branch": branch_name,
    })

    # Ensure layout only after checkout so branch-tracked artifacts cannot collide
    # with untracked files created on the source branch.
    ensure_dirs_owned_by_openhands(research_dir)

    # For an identity-bearing instance, ensure the Role's shared cross-issue memory
    # file exists (.sciencehands/<ROLE>/memory.md) and seed it back to the agent.
    identity = os.environ.get("SCIENCEHANDS_IDENTITY", "").strip()
    role_memory_content = ""
    if identity:
        role_memory = project_root / sciencehands_base_segment() / "memory.md"
        role_memory.parent.mkdir(parents=True, exist_ok=True)
        if not role_memory.exists():
            role_memory.write_text(
                f"# Shared memory — {identity}\n\n"
                "Cross-issue notes accumulated by this team member; summaries of "
                "completed Issues are appended here. Read before starting new work.\n"
            )
        try:
            role_memory_content = role_memory.read_text()
        except OSError as e:
            debug_info.append(f"role_memory read warn: {e}")

    # Idempotency: plan.md already present means task_intake ran before for this Issue.
    # Skip re-posting the intake comment below (avoids a duplicate on a second call).
    already_initialized = (research_dir / "plan.md").exists()

    # Write Plan.md *only* with the two sections you want
    if already_initialized:
        debug_info.append("plan.md already exists, skipping")
    else:
        new_plan = render_research_spec(research_question, domain_knowledge)
        write_text(research_dir / "plan.md", new_plan)
    if (research_dir / "AGENTS.md").exists():
        debug_info.append("AGENTS.md already exists, skipping")
    else:
        write_text(research_dir / "AGENTS.md", "# Issue-scoped Agent Memory\n")

    base_message = (
        "Task already initialized for this Issue; ensured the branch. "
        "Do not call task_intake again — proceed with the work."
        if already_initialized
        else "Research task initialized (plan.md, AGENTS.md, branch created)."
    )
    if role_memory_content.strip():
        base_message += (
            " Your Role's shared memory from prior Issues is in `role_memory` below — "
            "read it before planning to build on what this Identity already learned."
        )

    return {
        "success": True,
        "message": base_message,
        "already_initialized": already_initialized,
        # Prior cross-issue memory for this Identity (empty for a generic instance),
        # seeded so the agent builds on past work. Graduated via `graduate_memory`.
        "role_memory": role_memory_content,
        "debug_info": debug_info,
        "slug": slug,
        "branch": branch_name,
        "artifacts": [{"kind": "md", "path": [str(research_dir / "plan.md"), str(research_dir / "AGENTS.md")]}],
        "metrics": {
            "slug_source": slug_source,
            "branch_action": branch_info.get("action"),
        },
    }


def open_or_update_pull_request_handler(args: Dict[str, Any]) -> Dict[str, Any]:
    """Push the research branch and open (or update) its PR against the default branch.

    Replaces the manual ``git push`` + ``gh pr view/create`` flow the agent used to
    run in the terminal. Operates on the agent's own checkout — it must already be
    on the ``sciencehands/<slug>`` branch created by ``task_intake`` — so it never
    switches/creates branches and never commits to the default branch.

    Args:
      - title: PR title (required only when no PR exists yet for the branch).
      - body: PR description / summary (optional).
      - issue_number: originating Issue number; adds ``Closes #<n>`` to the body.
    """
    token = load_github_token()
    if not token:
        return tool_fail_return(
            step="open_or_update_pull_request",
            msg="GitHub token not available.",
            suggestion="Verify the agent GH token.",
            debug_info={},
        )
    os.environ["GH_TOKEN"] = token
    os.environ["GITHUB_TOKEN"] = token

    root = Path(
        config.get("project.root")
        or os.environ.get("PROJECT_ROOT", "/workspace/project")
    )
    if not (root / ".git").exists():
        return tool_fail_return(
            step="open_or_update_pull_request",
            msg=f"No git repository at project root: {root}",
            suggestion="Run task_intake first so the repo and research branch are set up.",
            debug_info={"project_root": str(root)},
        )
    branch = config.get("project.branch")
    if not branch:
        return tool_fail_return(
            step="open_or_update_pull_request",
            msg="No project branch configured.",
            suggestion="Run task_intake first to create the research branch.",
            debug_info={},
        )

    current = _run_git(root, ["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()
    if current != branch:
        return tool_fail_return(
            step="open_or_update_pull_request",
            msg=f"Not on the research branch (currently on '{current}', expected '{branch}').",
            suggestion="Do not create/switch branches manually; re-run task_intake to restore the research branch, then retry.",
            debug_info={"current_branch": current, "expected_branch": branch},
        )

    default = _default_branch(root)
    if branch == default:
        return tool_fail_return(
            step="open_or_update_pull_request",
            msg=f"Research branch equals the default branch ('{default}'); refusing to open a PR.",
            suggestion="Ensure task_intake created a sciencehands/<slug> branch.",
            debug_info={},
        )

    push = _run_git(root, ["push", "-u", "origin", branch])
    if push.returncode != 0:
        return tool_fail_return(
            step="open_or_update_pull_request",
            msg=f"git push failed: {push.stderr.strip()}",
            suggestion="The token may lack write access to the repo.",
            debug_info={},
        )

    title = (args.get("title") or "").strip()
    body = (args.get("body") or "").strip()
    issue_number = args.get("issue_number")
    if issue_number:
        ref = f"Closes #{issue_number}"
        if f"#{issue_number}" not in body:
            body = (body + "\n\n" + ref).strip() if body else ref

    # Reuse the existing PR for this branch if there is one (one PR per branch).
    view = _run_gh(root, ["pr", "view", branch, "--json", "url", "-q", ".url"])
    existing_url = view.stdout.strip() if view.returncode == 0 else ""
    if existing_url:
        if title or body:
            edit = ["pr", "edit", branch]
            if title:
                edit += ["--title", title]
            if body:
                edit += ["--body", body]
            _run_gh(root, edit)
        return {
            "success": True,
            "blocked": False,
            "message": f"Pushed commits and updated the existing pull request: {existing_url}",
        }

    if not title:
        return tool_fail_return(
            step="open_or_update_pull_request",
            msg="No existing PR for this branch and no 'title' provided to open one.",
            suggestion="Provide a concise 'title' (and a 'body' summary) to open the PR.",
            debug_info={},
        )
    create = _run_gh(
        root,
        [
            "pr",
            "create",
            "--base",
            default,
            "--head",
            branch,
            "--title",
            title,
            "--body",
            body or title,
        ],
    )
    out = (create.stdout or "").strip()
    url = next(
        (ln.strip() for ln in out.splitlines() if ln.strip().startswith("http")), ""
    )
    if create.returncode != 0 or not url:
        return tool_fail_return(
            step="open_or_update_pull_request",
            msg=f"gh pr create failed: {create.stderr.strip() or out}",
            suggestion="Check gh auth and that the token has PR write access.",
            debug_info={"stdout": out},
        )
    return {
        "success": True,
        "blocked": False,
        "message": f"Opened pull request: {url}",
    }


def graduate_memory_handler(args: Dict[str, Any]) -> Dict[str, Any]:
    """Fold this Issue's learnings into the Role's shared cross-issue memory.

    Cosolver-only, called at task completion. The cosolver — which did the work and
    already maintains the Issue-scoped ``AGENTS.md`` — distills a short, durable
    summary of what it learned; this tool appends it to the Role's
    ``.sciencehands/<identity>/memory.md`` (in the cosolver's own checkout), so it is
    committed with the work and ships in the PR. No-op for a generic (identity-less)
    instance, which has no Role memory.

    Args:
        args: dict containing
            - summary (str): required. A short, self-contained summary of what was
                learned/done on this Issue (distilled from its ``AGENTS.md``) that is
                reusable on this Identity's future tasks.
    """
    summary = (args.get("summary") or "").strip()
    if not summary:
        return tool_fail_return(
            step="graduate_memory",
            msg="Missing required field: summary",
            suggestion="Pass a short summary of what this Issue taught the Identity "
            "(distilled from its AGENTS.md) to fold into the Role's memory.md.",
            debug_info=[f"args_keys={list(args.keys())}"],
        )

    identity = os.environ.get("SCIENCEHANDS_IDENTITY", "").strip()
    if not identity:
        return {
            "success": True,
            "blocked": False,
            "message": (
                "Generic cosolver (no team Identity) — no Role memory to update; skipped."
            ),
        }

    project_root = Path(
        config.get("project.root") or os.environ.get("PROJECT_ROOT", "/workspace/project")
    )
    issue_number = config.get("repo.issue_number") or "?"
    # sciencehands_base_segment() -> ".sciencehands/<identity>" when SCIENCEHANDS_IDENTITY
    # is set (same location task_intake seeds the memory.md stub).
    memory_path = project_root / sciencehands_base_segment() / "memory.md"
    memory_path.parent.mkdir(parents=True, exist_ok=True)
    base = (
        memory_path.read_text()
        if memory_path.exists()
        else f"# Shared memory — {identity}\n\n"
        "Cross-issue notes accumulated by this team member; read before new work.\n"
    )
    section = (
        f"## Issue #{issue_number} — {datetime.now().date().isoformat()}\n{summary}\n"
    )
    write_text(memory_path, base.rstrip() + "\n\n" + section)
    return {
        "success": True,
        "blocked": False,
        "message": (
            f"Graduated Issue #{issue_number} learnings into {memory_path}. "
            "Commit it with your work so it ships in the PR."
        ),
        "path": str(memory_path),
    }
