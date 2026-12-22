<img alt="ScienceHands: research teams of humans and agents, native to GitHub" src="assets/sciencehands-banner-light.png#gh-light-mode-only">
<img alt="ScienceHands: research teams of humans and agents, native to GitHub" src="assets/sciencehands-banner-dark.png#gh-dark-mode-only">

# Overview

Open-source, self-hosted, co-work platform for science. Collaborate on your research with a custom team of agents and other humans out of a GitHub repository. Tag @sciencehands in a GitHub issue, pull request, or Team Discussion comment to steer the agent team.

A co-work platform for scientific research raises the questions:

1. When and where do we want humans to contribute their expertise and labor in this project? 

2. What am I willing to spend (added cost & complexity) to augment the work of my human team with an agent team? 

<video src="../assets/screenshots/demo-1.mp4" autoplay loop muted playsinline controls width="100%" aria-label="A demo of two scientists interacting with the ScienceHands Co-Advisor and a review agent"></video>

### How it works

Every repo's agent team starts with a Co-Advisor orchestrator agent to assist with team management. The Co-Advisor is instructed to dynamically recruit other agents to the team roster (visualized in a GitHub Team Discussion) and assign them specific roles. It also helps maintain a team plan, and is responsible for assigning a human owner for every task. A configurable heartbeat timer triggers it to periodically review changes to the repository and proactively submit a pull request updating the team roster and plan.

The agent team primarily consists of the Co-Advisor and role-based agents (e.g., a `literature_agent`) called *Co-solvers* that work out of GitHub issues. Their identities persist across completed issues, accumulating [role-specific memory](agent-team-harness.md#in-repo-memory-system) as the project evolves. These agents can be delegated research tasks, and tasks in the team plan can correspond to GitHub Issues. Humans can also open new GitHub Issues at any time to "chat" with ScienceHands about the current state of the project. 

### Where it runs

One team lead self-hosts the ScienceHands runtime on a server or laptop they trust. Each agent in the team runs in an isolated Docker container inside of a tmux session on that machine.  Currently, the team lead is responsible for providing the necessary model API keys for all agents on the team.

> **NOTE** It is recommended to run ScienceHands out of a private GitHub repository or to carefully manage *who* is able to trigger ScienceHands in a public repository ([set by GitHub role](app.md#who-can-trigger-sciencehands)). Other humans will be able to steer containerized agents running on *your* machine via GitHub!

## Get started

To install ScienceHands and get its first reply on an issue, follow the
[Installation](installation.md).

From there:

- **For team leads:** Learn to run and operate the [ScienceHands App](app.md), then how to [run a research project](github-research-guide.md).
- **Science customization:** Configure [Agent teams & configuration](agent-team-harness.md) and [Science Tools & MCP servers](tools.md).
- **For platform developers:** read the [Platform overview](overview.md), [App internals](app-internals.md), [Collaboration](collaboration.md), and [Agent Assembly](agent-assembly.md).

## Documentation intent

These pages reflect the current `sciencehands/` package and scripts in this repository. When package behavior changes, update docs in the same pull request to keep implementation and operations aligned.

## Cite

If you use ScienceHands in your research, please cite it using the metadata in
[CITATION.cff](https://github.com/NLR-Theseus/sciencehands/blob/main/CITATION.cff).
GitHub's **Cite this repository** button on the repository page formats it for you.
