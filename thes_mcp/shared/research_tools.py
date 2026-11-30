"""SHARED research/GitHub MCP tool wrappers.

Defined once and registered onto a server's FastMCP instance via
``register_tools``. Each wrapper forwards to ``sciencehands.handlers.call``.

Not an MCP server.
"""

from __future__ import annotations

import inspect
import os
from typing import Annotated, Any, Dict, Iterable, Optional, Union

from pydantic import Field

from sciencehands.handlers import call

# Appended to every tool description by ``register_tools``. Models occasionally
# wrap tool arguments in a `data` envelope, which fails schema validation before
# the tool ever runs.
TOOL_ARG_CONTRACT = """**Argument format**
Pass every argument as a direct, top-level keyword argument. Do NOT nest them
under a `data` key or any other wrapper.
- Correct:   {"repo": "owner/name", "issue_url": "..."}
- Incorrect: {"data": {"repo": "owner/name", "issue_url": "..."}}"""


async def task_intake(
    repo: Annotated[
        str, Field(description="repo: owner/name")
        ],
    research_question_or_task: Annotated[
        str,
        Field(description="Research question or task to initialize"),
    ],
    issue_url: Annotated[
        str,
        Field(
            description="Existing issue URL to use."
        ),
    ],
    domain_knowledge: Annotated[
        Optional[str],
        Field(description="Optional context included in the issue body and plan.md"),
    ] = None,
    branch_name: Annotated[
        Optional[str],
        Field(description="Existing branch name to use instead of generating a default `sciencehands/<slug>`"),
    ] = None
) -> Dict[str, Any]:
    """
    Initialize (or refresh) ScienceHands Issue-scoped agent.

    What it does
    - Validates and initializes issue-scoped ScienceHands config.
    - Uses the provided research task or question to derive a branch slug.
    - Reuses `branch_name` when provided; otherwise creates a new branch named `sciencehands/<slug>`.
    - Writes issue-scoped plan content at `.sciencehands/<base>/issue_<n>/plan.md`.
    - Initializes an empty AGENTS.md at `.sciencehands/<base>/issue_<n>/AGENTS.md` for issue-scoped agent memory.
      (`<base>` is `<ROLE>/` for an agent with a team Identity, else the flat `.sciencehands/`.)
    - Creates and/or checks out the research branch `sciencehands/<slug>`.

    **Input format**
    - repo: Required. Repository in `owner/name` format.
    - research_question_or_task: Required. Research question or task to initialize.
    - issue_url: Required. Existing issue URL to work on that issue.
    - domain_knowledge: Optional context for issue and plan scaffolding.
    - branch_name: Optional existing branch name with pre-existing Issue work
                 to use instead of generating a new default `sciencehands/<slug>`.

    Returns
    - success/debug_info/slug/branch/artifacts/metrics.
    - `metrics.branch_action` is one of:
      `{created_new, checked_out_existing_local, tracked_remote, already_on_branch, skipped}`.
      If it is `skipped`, do not commit until branch setup is fixed.
    """
    return await call(
        "task_intake",
        research_question_or_task=research_question_or_task,
        domain_knowledge=domain_knowledge,
        repo=repo,
        issue_url=issue_url,
        branch_name=branch_name,
    )


async def persist_research_scope(
    scope_proposal: Annotated[
        Union[Dict[str, Any], str],
        Field(description="Scope proposal from scope_propose"),
    ],
    issue_url: Annotated[
        Optional[str],
        Field(
            description="GitHub issue URL to post to; if not provided, will try to use config.repo.rq_issue_url"
        ),
    ] = None,
) -> Dict[str, Any]:
    """
    Research scoping checkpoint.

    What it does
    - Creates a Markdown file - research/<slug>/scope.md - with comprehensive analysis
    - Posts a comment to a GitHub Issue with scope proposal summary.

    When to use
    - After brainstorming research scope, e.g., with the scope-propose skill, to save the new scope and log the work to a GitHub Issue.

    Inputs Required
    - scope_proposal (Required): JSON object with the following structure:
        {
            "sub_questions": [list of sub-research questions],
            "goals": [list of research goals],
            "assumptions": [list of assumptions],
            "risks": [list of potential risks],
            "decision_criteria": [list of criteria for evaluating hypotheses],
            "data_hints": [list of suggested data sources or collection hints],
            "ambiguity": float (0.0-1.0, default 0.5) - degree of uncertainty in scope,
            "ambiguity_rationale": string explaining the ambiguity level
        }

    Outputs and side effects
    - Creates research/<slug>/scope.md
    - GitHub issue comment
    """
    return await call(
        "persist_research_scope", scope_proposal=scope_proposal, issue_url=issue_url
    )


async def persist_hypotheses(
    hypothesis: Annotated[
        Union[Dict[str, Any], str],
        Field(description="Hypothesis JSON from propose-hypotheses skill"),
    ],
    issue_url: Annotated[
        Optional[str],
        Field(
            description="GitHub issue URL to post to; if not provided, will try to use config.repo.rq_issue_url"
        ),
    ] = None,
) -> Dict[str, Any]:
    """
    Create/update a hypothesis registry from the proposed hypotheses.

    What it does
    - Writes/updates `research/<slug>/hypotheses.yaml` and logs a normalized entry in `score_updates.yaml`
    - Posts a comment to a GitHub Issue with hypothesis registry summary.

    When to use
    - After propose-hypotheses JSON is generated to finalize the hypothesis registry before proceeding to workplan generation

    Inputs Required
    - hypothesis: JSON object with the following structure:
        {
            "hypotheses": [
                {
                    "statement": string - the hypothesis statement,
                    "rationale": string - reasoning behind the hypothesis,
                    "evidence_basis": string - supporting evidence or prior work,
                    "testability": string - how the hypothesis can be tested
                },
                ...
            ],
            "ambiguity_score": float (0.0-1.0, default 0.5) - degree of uncertainty
        }
    - issue_url: (Optional) GitHub issue URL to post to.

    Outputs & files
    - Updated `hypotheses.yaml` with newly added hypotheses (score=10 unless overridden)
    - GitHub issue comment
    """
    return await call("persist_hypotheses", hypothesis=hypothesis, issue_url=issue_url)


async def persist_planmd_as_subissue(
    plan_id: Annotated[
        str, Field(description="Plan identifier, e.g., 'plan_001'")
    ] = None,
    plan_md: Annotated[
        Optional[str], Field(description="Plan.md file contents")
    ] = None,
    issue_url: Annotated[
        Optional[str],
        Field(
            description="Parent GitHub issue URL to post to; if not provided, will try to use config.repo.rq_issue_url"
        ),
    ] = None,
) -> Dict[str, Any]:
    """
    Opens a GitHub subissue for this given plan.md using github-cli `gh`, under a parent research question or problem Issue.

    What it does
    - Creates a subissue titled like “[Plan subissue]: <plan_title>” that is a subissue to the main research question issue

    When to use
    - After creating a workplan plan.md to establish the work in a visible, scoped subissue on Github

    Inputs Required:
    - plan_id: The identifier of the plan, e.g., "plan_001". This is used to locate the corresponding plan.md file within the SH config.
    - plan_md (Optional): Raw markdown content of the plan.md file to be posted in the subissue body. Prior to calling this tool, read the plan.md file.
    - issue_url (Optional): If providing plan.md content directly, use the parent Issue URL given by `issue_url` to create the sub-issue, instead of relying on config.repo.rq_issue_url.

    Input should include the plan identifier `plan_id`. It may also include the exact contents of the relevant plan.md.

    Failure policy
    - On GitHub CLI auth/repo errors: set blocked=true and suggestions
    - Do not silently continue when subissue creation fails

    Side effects
    - Network write to GitHub
    - Returns: issue URL
    """
    return await call(
        "persist_planmd_as_subissue",
        plan_id=plan_id,
        plan_md=plan_md,
        issue_url=issue_url,
    )


async def open_or_update_pull_request(
    title: Annotated[
        Optional[str],
        Field(
            description="PR title. Required only when no PR exists yet for the research branch."
        ),
    ] = None,
    body: Annotated[
        Optional[str],
        Field(description="PR description summarizing the work done this session."),
    ] = None,
    issue_number: Annotated[
        Optional[int],
        Field(
            description="Originating GitHub Issue number; adds 'Closes #<n>' to the PR body."
        ),
    ] = None,
) -> Dict[str, Any]:
    """
    **What it does**
    - Pushes your research branch (`sciencehands/<slug>`, created by `task_intake`) and opens a
      pull request against the repository's default branch, or updates the existing PR for that
      branch (one PR per session/issue).
    - It never creates/switches branches and never commits to the default branch; you must
      already be on the research branch (the tool verifies this).

    **When to use this tool**
    - At the end of a session in which you made **at least one commit** on the research branch,
      BEFORE posting your final GitHub issue comment. Include the returned PR URL in that comment.
    - If you made zero commits (e.g. you only answered a question), do not call this tool.

    **Input format**
    - title (optional): PR title; required only when opening a brand-new PR.
    - body (optional): a short summary of the work.
    - issue_number (optional): the originating Issue number; adds `Closes #<n>` to the body.

    **Returns**
    A dictionary with the success status, blocked status, and a message containing the opened or
    updated PR URL.
    """
    return await call(
        "open_or_update_pull_request",
        title=title,
        body=body,
        issue_number=issue_number,
    )


# Tools shared across the github_research, cosolver, and delegation servers.
SHARED_TOOLS = {
    "task_intake": task_intake,
    #"persist_research_scope": persist_research_scope,
    #"persist_hypotheses": persist_hypotheses,
    #"persist_planmd_as_subissue": persist_planmd_as_subissue,
    "open_or_update_pull_request": open_or_update_pull_request,
}


def parse_ablate(value: Optional[str]) -> set[str]:
    """Parse a comma-separated ablation list (falls back to SCIENCEHANDS_ABLATE_TOOLS)."""
    if value is None:
        value = os.environ.get("SCIENCEHANDS_ABLATE_TOOLS", "")
    return {t.strip() for t in value.split(",") if t.strip()}


def register_tools(
    mcp, tools: Dict[str, Any], *, ablate: Iterable[str] = ()
) -> list[str]:
    """Register ``tools`` (name -> async fn) onto ``mcp``, skipping any in ``ablate``.

    ``mcp.tool(name=...)`` is the FastMCP decorator applied programmatically.
    Each description is the tool's docstring plus ``TOOL_ARG_CONTRACT``; passing
    it explicitly avoids mutating the shared function objects, which several
    servers register by reference.

    Returns the names actually registered.
    """
    ablate = set(ablate)
    registered: list[str] = []
    for name, fn in tools.items():
        if name in ablate:
            continue
        description = f"{inspect.getdoc(fn) or ''}\n\n{TOOL_ARG_CONTRACT}".lstrip()
        mcp.tool(name=name, description=description)(fn)
        registered.append(name)
    return registered
