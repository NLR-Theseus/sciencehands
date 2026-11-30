# ScienceHands Platform Documentation

Today, many computational scientific research projects are multi-player. ScienceHands is an open, extensible platform for multiple humans collaborating with role-differentiated agents out of hosted repository management systems like GitHub. In ScienceHands, human users interact with a team of *persistent* Agent team members and a Co-Advisor Agent that helps manage the multi-human multi-agent research team. Human users can tag `@sciencehands` in a GitHub discussion post, Issues, and Pull Requests to interact with the ScienceHands agent team. ScienceHands acts on the repo as a GitHub App, a bot identity of its own, separate from every human on the team. The Co-Advisor asynchronously delegates work to other persistent agents running locally inside Docker containers running in tmux sessions on the machine of the human team lead (i.e., PI) running the application.

Right now, humans primarily interact with our platform through `GitHub.com`, not a terminal, although we support commandline interface (CLI) interaction for exploration. 

### GitHub interaction channels

* GitHub Discussions: Human-agent team management happens via a pinned Team Roster discussion thread, with the ScienceHands Co-Advisor helping co-manage a team roster and team plan. Request updates via pull request (PR) to the team roster and plan, or trigger it asynchronously via a heartbeat timer, throughout a research project. 
* GitHub Issues: ScienceHands's role-differentiated workers are also called "Co-Solvers", and work out of Issues. These persistent agents can be delegated research tasks (e.g., a particular task in the team plan corresponds to a GitHub Issue). Humans can also open GitHub Issues at any time to "chat" with ScienceHands about the current state of the project. A LiteratureAgent "Co-Solver" has memory and reputational information that evolves over time, persisting across Issues.
* GitHub PRs: ScienceHands delegates work to Agents that work out of `sciencehands/<slug>` git branches and, when a task is deemed completed, the Agent opens a PR for human review. Humans can also open PRs to complete their own task and contribute their own code to the repo, and propose changes to the team plan or roster.

Upcoming features include higher levels of initiative taking by ScienceHands, including the ability to propose new tasks, new team members, and new research directions by "jumping in" at the right time.

## Get started

To install ScienceHands and get its first reply on an issue, follow
[Getting started](getting-started.md).

## Recommended reading path

After that, read in this order:

| Step | Page | Why it matters |
|---|---|---|
| 1 | [Overview](sciencehands/overview.md) | Understand package structure and agent roles |
| 2 | [Bring your own GitHub App](sciencehands/github-app.md) | Set up the GitHub App that ScienceHands acts as (if your team already has one, join it instead) |
| 3 | [App](sciencehands/app.md) | Learn GitHub-triggered daemon operation and session routing |
| 4 | [Agent team harness](sciencehands/agent-team-harness.md) | Select teams and use developer or production overlays |
| 5 | [Agent Model](sciencehands/agent.md) | Configure YAML files and understand runtime permissions |
| 6 | [System Prompts](sciencehands/system-prompts.md) + [Tools](sciencehands/tools.md) | Understand prompt assembly and available tools |


## Documentation intent

These pages reflect the current `sciencehands/` package and scripts in this repository. When package behavior changes, update docs in the same pull request to keep implementation and operations aligned.

## Cite

If you use ScienceHands in your research, please cite it using the metadata in
[CITATION.cff](https://github.com/NLR-Theseus/sciencehands/blob/main/CITATION.cff).
GitHub's **Cite this repository** button on the repository page formats it for you.
