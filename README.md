<img alt="ScienceHands: research teams of humans and agents, native to GitHub" src="docs/assets/sciencehands-banner-light.png#gh-light-mode-only">
<img alt="ScienceHands: research teams of humans and agents, native to GitHub" src="docs/assets/sciencehands-banner-dark.png#gh-dark-mode-only">

[![License: BSD 3-Clause](https://img.shields.io/badge/license-BSD%203--Clause-blue)](LICENSE)
[![View latest releases](https://img.shields.io/badge/releases-view%20latest-orange)](https://github.com/NLR-Theseus/sciencehands/releases)

# Overview

Open-source, self-hosted, co-work platform for science. Collaborate on your research with a custom team of agents and other humans out of a GitHub repository. Tag @sciencehands in a GitHub discussion, issue, or pull request to steer the agent team.

A co-work platform for scientific research raises the questions:

1. When and where do we want humans to contribute their expertise and labor in this project? 

2. What am I willing to spend (added cost & harness complexity) to augment the work of my human team with an agent team? 


### How it works

Every repo's agent team starts with a Co-Advisor orchestrator agent to assist with team management. The Co-Advisor is instructed to dynamically recruit other agents to the team roster (visualized in a GitHub Team Discussion) and assign them specific roles. It also helps maintain a team plan, and is responsible for assigning a human owner for every task. A heartbeat timer triggers it to periodically review changes to the repository and proactively submit a pull request updating the team roster and plan.

The agent team primarily consists of the Co-Advisor and role-based agents (e.g., a `literature_agent`) called *Co-solvers* that work out of GitHub issues. Their identities persist across completed issues, accumulating [role-specific memory](agent-team-harness.md#in-repo-memory-system) as the project evolves. These agents can be delegated research tasks, and tasks in the team plan correspond to GitHub Issues. Humans can also open a new GitHub Issue at any time to chat with ScienceHands about the current state of the project. 

### Where it runs

One team lead self-hosts the ScienceHands runtime on a server or laptop they trust. Each agent in the team runs in an isolated Docker container inside of a tmux session on that machine.  Currently, the team lead is responsible for providing the necessary model API keys for all agents on the team.

> **NOTE** It is recommended to run ScienceHands out of a private GitHub repository or to carefully manage *who* is able to trigger ScienceHands in a public repository. Other humans will be able to steer containerized agents running on *your* machine via GitHub!

## Quickstart

You need Docker, tmux, the GitHub CLI (`gh`), [uv](https://docs.astral.sh/uv/), and an LLM
provider. The full walkthrough, with what each step does, is
[Getting started](https://nlr-theseus.github.io/sciencehands/getting-started/)
([`docs/getting-started.md`](docs/getting-started.md) in this repository).

```bash
# Install
git clone --recurse-submodules https://github.com/NLR-Theseus/sciencehands.git
cd sciencehands
uv sync --locked

# LiteLLM proxy: add your provider and a master_key to config.yaml, then leave it running.
# Run it outside the project's virtualenv: the litellm there lacks the proxy extras.
uv tool install --with python-multipart "litellm[proxy]==1.81.16"
cp litellm/example.config.yaml litellm/config.yaml
litellm --config litellm/config.yaml

# In another terminal, from the repository root
source .venv/bin/activate

# A GitHub App for the agents (or `github-app join` your team's)
sciencehands github-app create

# Turn on Discussions in the repo, then set up the Team Renderer App
sciencehands github-app create --renderer --repo OWNER/REPO

# Write your settings and run the health checks
sciencehands init --repo OWNER/REPO

# Run the daemon, then mention @sciencehands in an issue
sciencehands start --repo OWNER/REPO
```

## Documentation and contributing

* Full documentation: [nlr-theseus.github.io/sciencehands](https://nlr-theseus.github.io/sciencehands/) (the pages under [`docs/`](docs/)).
* To contribute, see [CONTRIBUTING.md](CONTRIBUTING.md), including its policy on AI-assisted contributions and how to run the tests.


## Science customization 

Customize the set of recruitable science agents with community-contributed or your own domain-specific [Agent Skills](https://github.com/NLR-Theseus/sciencehands-awesome-contrib/tree/main/skills) and MCP tools (e.g., GPU access via the NERSC Perlmutter superfacility API). 

## License

ScienceHands is released under the [BSD 3-Clause License](LICENSE).
Copyright (c) 2026 Alliance for Energy Innovation, LLC, Rensselaer Polytechnic Institute, Johns Hopkins University, and Battelle Memorial Institute.

This software was generated using artificial intelligence; see [DISCLAIMER](DISCLAIMER).

## Acknowledgment

ScienceHands was developed at the National Laboratory of the Rockies (NLR), which is operated by Alliance for Energy Innovation, LLC for the U.S. Department of Energy (DOE).
