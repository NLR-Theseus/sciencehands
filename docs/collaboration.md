# Collaboration

ScienceHands agents coordinate with humans and with each other through a set of
role-specific MCP servers backed by shared Python handlers
(`sciencehands.handlers`) and a periodic team-management heartbeat.

## Team management heartbeat

The daemon sends periodic `team_heartbeat` triggers to the Co-Advisor so it can reconcile the team roster (`team.json`), research plan (`team_plan.md`), and pinned discussion in one batch instead of opening a PR on every event.

- **Cadence:** The first heartbeat fires `time_to_first_heartbeat_minutes`
  after daemon startup, and subsequent beats run on the fixed
  `heartbeat_static_interval_hours` interval. Cadence state is saved under
  `state["heartbeat"]` so it survives daemon restarts.
- **What each beat includes:** A digest of repository changes since the last
  beat (issues, PRs, commits) plus the status of active cosolver sessions. The
  daemon also updates its cost-tracker comment on the pinned **Team Roster and
  Discussion** thread on each beat.
- **Safe checkout refresh:** Before delivering a heartbeat, the runner tries to
  fast-forward a clean default-branch checkout from `origin`. If there are
  local edits, unpushed commits, divergence, a different checked-out branch, or
  a fetch error, it reports a refresh failure rather than resetting or
  switching branches.
- **Stale-update protection:** Before proposing roster/plan changes with
  `submit_team_roster_and_plan_update`, the Co-Advisor captures
  `git rev-parse HEAD` as `base_commit`, then reads `team.json` and
  `team_plan.md`. The tool compares both files at `base_commit` against the
  freshly fetched default branch and rejects the update if either changed
  (unrelated remote commits do not block submission).
- **Branch discovery:** The `render_team.yaml` GitHub Action scans remote
  `sciencehands/issue-<N>-*` branches and writes `plan.githubBranch` for
  members assigned to those issues; the Co-Advisor preserves those values when
  updating `team.json`.

## Collaboration MCP servers

### Shared GitHub research tools

The git and pull-request tools shared across `cosolver` and `swe_agent` live in
`thes_mcp/shared/research_tools.py` (`SHARED_TOOLS`):

- `task_intake` — sets up the issue branch (`sciencehands/issue-<N>-<slug>`),
  creates `.sciencehands/<identity>/issue_<N>/plan.md` and `AGENTS.md` (or
  `.sciencehands/issue_<N>/` for a generic cosolver), and returns prior
  `.sciencehands/<identity>/memory.md` as `role_memory` for named identities.
- `open_or_update_pull_request` — checks that the agent is on its issue branch
  (never the default branch), pushes, and opens or updates a PR.

**Disabling tools for experiments (`ablate`):** Each server accepts
`--ablate name1,name2` (or `SCIENCEHANDS_ABLATE_TOOLS`) to skip registering
specific tools. In role YAML, an `ablate:` list is passed through
`{ablate_args}`:

```yaml
default:            # cosolver profile
  ablate: [task_intake, open_or_update_pull_request]
  mcpServers: { cosolver: *cosolver_docker }
```

### Cosolver server

- **Server name:** `cosolver`
- **Implementation:** `thes_mcp/cosolver/mcp_server.py`

| Tool | What it does | Key inputs |
|---|---|---|
| `task_intake` | Sets up the issue branch, `plan.md`, and `AGENTS.md`; returns `role_memory` for named identities. | `repo`, `research_question_or_task`, `issue_url`, optional `domain_knowledge`, `branch_name` |
| `open_or_update_pull_request` | Pushes the issue branch and opens or updates a PR against the default branch. | optional `title`, `body`, `issue_number` |
| `graduate_memory` | Appends a distilled summary from `AGENTS.md` into `.sciencehands/<identity>/memory.md` so future issues inherit it. | `memory_summary` |
| `post_issue_PR_comment` | Posts progress updates or questions on a GitHub issue or PR. | `issue_PR_url`, `comment`, optional `username_tag` |
| `post_team_discussion_comment` | Replies on the pinned "Team Roster and Discussion" thread. | `body`, optional `reply_to_comment_id` |
| `message_coadvisor` | Sends an async status update or question to the Co-Advisor via the session outbox. | `message` |

### Coadvisor server

- **Server name:** `coadvisor`
- **Implementation:** `thes_mcp/coadvisor/delegation_mcp_server.py` (team-management handlers in `sciencehands.tools.team_management`)

| Tool | What it does | Key inputs |
|---|---|---|
| `async_delegate_tool` | Delegates a research task to a cosolver (creates a GitHub issue first if `issue_url` is omitted). | `task_description`, optional `issue_url`, `identity`, `identity_class` |
| `delegate_to_swe_agent` | Delegates a small, non-scientific software-engineering task to a short-lived SWE-agent. | `task_description`, optional `issue_url` |
| `message_cosolver` | Sends an async follow-up message to the cosolver working on a specific issue. | `message`, `issue_url` |
| `post_issue_PR_comment` | Posts status updates, questions, or coordination notes on a GitHub issue or PR. | `issue_PR_url`, `comment`, optional `username_tag` |
| `post_team_discussion_comment` | Posts or replies on the pinned "Team Roster and Discussion" thread (GraphQL). | `body`, optional `reply_to_comment_id` |
| `submit_team_roster_and_plan_update` | Validates updated `team.json` and `team_plan.md` against `base_commit` and opens a PR on an isolated branch/worktree. | `team_json`, `team_plan_md`, `change_summary`, `base_commit` |

### SWE-agent server

- **Server name:** `swe_agent`
- **Implementation:** `thes_mcp/swe_agent/mcp_server.py` (configured in `sciencehands/agents/config/swe-agent/default.yaml`)

The SWE-agent exposes only the two shared git/PR tools, remapped under `sciencehands_*` names:

| Tool name in `swe-agent` | Shared tool |
|---|---|
| `sciencehands_task_intake` | `task_intake` |
| `sciencehands_open_or_update_pull_request` | `open_or_update_pull_request` |

Both Docker and local profiles pass the target repo checkout as `PROJECT_ROOT`
(`/workspace/project/<repo_name>` in Docker, not `/workspace`), so git commands
run inside the cloned repository. When the Co-Advisor delegates a task, the
runner places the delegated instructions under `Your task` alongside any linked
issue/PR thread context rather than replacing the delegation with the issue
body.

**Paid end-to-end test:** To verify live Co-Advisor → SWE-agent delegation,
branch/PR creation, transcript persistence, and automatic SWE shutdown against
a disposable repo (spends LLM credits; cleans up its issue, PR, and branch):

```bash
REPO=OWNER/DISPOSABLE-TEST-REPO uv run pytest \
  tests/app/test_swe_agent_delegation_e2e.py --run-integration -s
```

The test timeout defaults to 900 seconds (`SCIENCEHANDS_E2E_TIMEOUT`).
