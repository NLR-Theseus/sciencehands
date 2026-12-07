<img alt="ScienceHands: research teams of humans and agents, native to GitHub" src="assets/sciencehands-banner-light.png#gh-light-mode-only">
<img alt="ScienceHands: research teams of humans and agents, native to GitHub" src="assets/sciencehands-banner-dark.png#gh-dark-mode-only">

# ScienceHands

Today, many computational scientific research projects are team-based. ScienceHands is an open, extensible platform for multiple humans collaborating with role-differentiated agents out of hosted repository management systems like GitHub. In ScienceHands, human users interact with a team of *persistent* Agent team members and a Co-Advisor Agent that helps manage the multi-human multi-agent research team. Human users can tag `@sciencehands` in a GitHub discussion post, Issues, and Pull Requests to interact with the ScienceHands agent team. ScienceHands acts on the repo as a GitHub App, a bot identity of its own, separate from every human on the team. The Co-Advisor asynchronously delegates work to other persistent agents running locally inside Docker containers running in tmux sessions on the machine of the human team lead (i.e., PI) running the application.

Right now, humans primarily interact with our platform through `GitHub.com`, not a terminal, although we support commandline interface (CLI) interaction for exploration. 

### GitHub interaction channels

* GitHub Discussions: Human-agent team management happens via a pinned Team Roster discussion thread, with the ScienceHands Co-Advisor helping co-manage a team roster and team plan. Request updates via pull request (PR) to the team roster and plan, or trigger it asynchronously via a heartbeat timer, throughout a research project. 
* GitHub Issues: ScienceHands's role-differentiated workers are also called "Co-Solvers", and work out of Issues. These persistent agents can be delegated research tasks (e.g., a particular task in the team plan corresponds to a GitHub Issue). Humans can also open GitHub Issues at any time to "chat" with ScienceHands about the current state of the project. A LiteratureAgent "Co-Solver" has memory and reputational information that evolves over time, persisting across Issues.
* GitHub PRs: ScienceHands delegates work to Agents that work out of `sciencehands/<slug>` git branches and, when a task is deemed completed, the Agent opens a PR for human review. Humans can also open PRs to complete their own task and contribute their own code to the repo, and propose changes to the team plan or roster.

Upcoming features include higher levels of initiative taking by ScienceHands, including the ability to propose new tasks, new team members, and new research directions by "jumping in" at the right time.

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

## License

ScienceHands is released under the [BSD 3-Clause License](LICENSE).
Copyright (c) 2026 Alliance for Energy Innovation, LLC, Rensselaer Polytechnic Institute, Johns Hopkins University, and Battelle Memorial Institute.

This software was generated using artificial intelligence; see [DISCLAIMER](DISCLAIMER).

## Acknowledgment

ScienceHands was developed at the National Laboratory of the Rockies (NLR), which is operated by Alliance for Energy Innovation, LLC for the U.S. Department of Energy (DOE).
