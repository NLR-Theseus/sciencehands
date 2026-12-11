# Agent Teams

## Agent Team Architecture

ScienceHands has a hybrid, hierarchical agent team architecture with:

- One orchestrator, the Co-Advisor agent
- Multiple role-based agent team members (Co-solvers), dynamically recruited and given asynchronously delegated tasks by the Co-Advisor
- Short-lived software engineering agents for quick tasks, not considered part of the persistent agent team
- Sub-agents, given synchronously (blocking) delegated tasks by role-based agents

Recruitable co-solver classes in the default team:

- `data_analysis_agent` for scientific data analysis & statistics
- `literature_agent` for literature-oriented work. Has the Open Deep Research MCP server.
- `computational_scientist_agent` for computational and HPC execution support. Has an HPC MCP server for runnig CPU/GPU jobs.
- `reviewer_agent` for independent review

## In-Repo Memory System

Agent memory is stored as plain Markdown files inside the target repository under `.sciencehands/` so it is reviewable in PRs and persists across sessions:

For role-based agents, two types of in-repo memory are used:

- **Per-issue working memory (`AGENTS.md` and `plan.md`):** When a cosolver starts an issue, `task_intake` creates `.sciencehands/<identity>/issue_<N>/AGENTS.md` and `plan.md` (or `.sciencehands/issue_<N>/` for a generic cosolver). The agent updates `plan.md` and records issue-specific findings, failed attempts, and working notes in `AGENTS.md` as it works.
- **Per-role, cross-issue memory (`memory.md`):** Named team identities also maintain a shared `.sciencehands/<identity>/memory.md` that persists across issues. `task_intake` reads this file and returns it to the agent as `role_memory` at the start of every new issue. Before opening its final PR, the agent calls `graduate_memory` to distill reusable lessons into `.sciencehands/<identity>/memory.md` and commits the update with the PR so future tasks inherit it.

## Next Steps

- If you want to learn more about how to customize the agents in the agent team for 
your scientific project, [read our guide](configuration.md).

- If you want to read up on the science tools that come packaged with ScienceHands, check out [Science Tools](tools.md).