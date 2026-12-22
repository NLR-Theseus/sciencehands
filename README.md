<img alt="ScienceHands: research teams of humans and agents, native to GitHub" src="docs/assets/sciencehands-banner-light.png#gh-light-mode-only">
<img alt="ScienceHands: research teams of humans and agents, native to GitHub" src="docs/assets/sciencehands-banner-dark.png#gh-dark-mode-only">

[![License: BSD 3-Clause](https://img.shields.io/badge/license-BSD%203--Clause-blue)](LICENSE)
[![View latest releases](https://img.shields.io/badge/releases-view%20latest-orange)](https://github.com/NLR-Theseus/sciencehands/releases)

# Overview

Open-source, self-hosted, co-work platform for science. Collaborate on your research with a custom team of agents and other humans out of a GitHub repository. Tag @sciencehands in a GitHub discussion, issue, or pull request to steer the agent team.

A co-work platform for scientific research raises the questions:

1. When and where do we want humans to contribute their expertise and labor in this project? 

2. What am I willing to spend (added cost & harness complexity) to augment the work of my human team with an agent team? 

<video src="docs/assets/screenshots/demo-1.mp4" autoplay loop muted playsinline controls width="100%" aria-label="A demo of two scientists interacting with the ScienceHands Co-Advisor and a review agent"></video>

### How it works

Every repo's agent team starts with a Co-Advisor orchestrator agent to assist with team management. The Co-Advisor is instructed to dynamically recruit other agents to the team roster (visualized in a GitHub Team Discussion) and assign them specific roles. It also helps maintain a team plan, and is responsible for assigning a human owner for every task. A configurable heartbeat timer triggers it to periodically review changes to the repository and proactively submit a pull request updating the team roster and plan.

The agent team primarily consists of the Co-Advisor and role-based agents (e.g., a `literature_agent`) called *Co-solvers* that work out of GitHub issues. Their identities persist across completed issues, accumulating [role-specific memory](agent-team-harness.md#in-repo-memory-system) as the project evolves. These agents can be delegated research tasks, and tasks in the team plan can correspond to GitHub Issues. Humans can also open a new GitHub Issue at any time to chat with ScienceHands about the current state of the project. 

### Where it runs

One team lead self-hosts the ScienceHands runtime on a server or laptop they trust. Each agent in the team runs in an isolated Docker container inside of a tmux session on that machine.  Currently, the team lead is responsible for providing the necessary model API keys for all agents on the team.

> **NOTE** It is recommended to run ScienceHands out of a private GitHub repository or to carefully manage *who* is able to trigger ScienceHands in a public repository ([set by GitHub role](https://nlr-theseus.github.io/sciencehands/app/#who-can-trigger-sciencehands)). Other humans will be able to steer containerized agents running on *your* machine via GitHub!

## Quickstart

With Git, Docker, tmux, [uv](https://docs.astral.sh/uv/), an LLM provider, and `gh`
logged in to your target repository's host, run a guided installer in a terminal:

```bash
set -o pipefail
curl -fsSL --proto '=https' --proto-redir '=https' \
  https://raw.githubusercontent.com/NLR-Theseus/sciencehands/main/install.sh |
  bash -s -- --repo OWNER/REPO
```

The installer clones ScienceHands into `./sh`. Replace `OWNER/REPO` with the repository
your agents will work on. For GitHub Enterprise Server, append `--host github.example.com`.
See the [installation guide](docs/installation.md) for authenticated downloads and manual setup.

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

This software was developed by the National Laboratory of the Rockies for the U.S.
Department of Energy (DOE), operated under Contract No. DE-AC36-08GO28308. It was
also supported in part by the Pacific Northwest National Laboratory, which is operated
by Battelle Memorial Institute for the U.S. Department of Energy under Contract DEAC05–76RLO1830. 
This work is supported by the U.S. Department
of Energy, Office of Science, ASCR under Award Number DE-SC0025425. 
This work also used resources of the National Energy Research Scientific
Computing Center (NERSC), a Department of Energy User Facility using NERSC award
ASCR-ERCAP0038273.