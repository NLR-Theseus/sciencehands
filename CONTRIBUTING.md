# Contributing to ScienceHands

Thank you for your interest in contributing to ScienceHands, an asynchronous
collaboration platform where humans and science agents work
together through GitHub issues, pull requests and Discussions.

This project is developed by researchers at the National Laboratory of the
Rockies (NLR), Pacific Northwest National Laboratory and collaborating
institutions. Contributions from the community are welcome.
We cannot promise that we will be able to accept every contribution.

## Code of Conduct

This project and everyone participating in it is governed by our
[Code of Conduct](./CODE_OF_CONDUCT.md). By participating, you are expected to
uphold this code.

## How Changes Reach This Repository

ScienceHands is developed in this repository. Maintainers and outside
contributors use the same flow: open an issue or pull request here, and an
accepted pull request is merged here after review. Releases are tags on `main`.

## How to Contribute

### Reporting Bugs

Before creating a bug report, please search existing issues; the problem may
already be known. When filing a new report, use the
[bug report template](.github/ISSUE_TEMPLATE/bug_report.md) and include:

- A clear and descriptive title
- The exact steps that reproduce the problem
- What you observed, and what you expected instead
- Your environment: OS, Python version, ScienceHands revision, agent-server
  image tag, LLM model, and GitHub host (github.com or GitHub Enterprise Server)
- The output of `sciencehands doctor`
- Logs or tracebacks, with credentials, private repository content and
  internal hostnames redacted

**Do not report security vulnerabilities or exposed secrets as issues.** Follow
[SECURITY.md](./SECURITY.md) instead.

### Suggesting Enhancements

Use the [feature request template](.github/ISSUE_TEMPLATE/feature_request.md).
Describe the current behavior, the proposed behavior, and why the change would
be useful. If it touches anything listed under *Compatibility* below, say so.

### Pull Requests

Open or reference an issue first for anything beyond a small fix. Keep each
pull request to one topic: don't combine cleanup with a behavior change.

Use the [pull request template](.github/pull_request_template.md), which asks
you to describe:

- the user-visible behavior;
- compatibility risks and how existing deployments migrate;
- tests run, and tests intentionally skipped (with the reason);
- any new dependency, with its license;
- documentation changes; and
- whether AI tools were primarily used to produce the change.

Keep commits reviewable, and do not rewrite another contributor's work without
coordinating with them first.

## Compatibility

People run ScienceHands as a long-lived daemon against their own repositories.
Unless an issue agrees on a migration, preserve:

- the `sciencehands` command and its subcommands and flags
- `SCIENCEHANDS_*` environment variables and the keys in `secrets.env`
- the GitHub App permissions documented in
  [the GitHub App guide](docs/sciencehands/github-app.md); a change that needs
  a new permission must say so, since every deployer has to grant it
- the team overlay format (see `docs/sciencehands/overlay-system.md`)
- the files ScienceHands writes into target repositories, such as
  `.sciencehands/`
- the agent-server image's interface, since deployers can pin an older image

## What Not to Commit

Do not add secrets, GitHub App private keys, LLM or gateway keys, personal
data, private repository content, internal hostnames, home-directory paths, or
third-party code without its license. See [SECURITY.md](./SECURITY.md) for the
full policy and what to do if a secret is committed. Use placeholders such as
`OWNER/REPO` and `/path/to/...` in docs and examples.

## Repository Layout

| Location | Contents |
|---|---|
| `sciencehands/` | The Python package: daemon and runners (`app/`), agent definitions and prompts (`agents/`), agent tools (`tools/`), team overlays (`team/`), prompt viewer (`viewer/`), CLI (`cli.py`) |
| `thes_mcp/` | MCP servers; `thes_mcp/third_party/odr` is the `open-deep-research` submodule |
| `third_party/sciencehands-awesome-contrib` | Submodule with contributed team overlays |
| `docker/` | The agent-server image and its locked requirements |
| `docs/`, `mkdocs.yml` | The documentation site |
| `scripts/` | Operational and CI scripts |
| `tests/` | The pytest suite, mirroring the package layout |

## Development Setup

1. Fork the repository, then clone your fork **with submodules**:

   ```bash
   git clone --recurse-submodules https://github.com/<your-username>/sciencehands.git
   cd sciencehands
   ```

   If you already cloned without them: `git submodule update --init --recursive`

2. Create a branch: `git checkout -b my-change`

3. Install [uv](https://docs.astral.sh/uv/) and set up the environment.
   ScienceHands needs Python 3.12 or 3.13.

   ```bash
   uv sync --locked
   source .venv/bin/activate
   ```

   Running the full platform (Docker, LiteLLM, a GitHub App) is covered in
   [Getting started](docs/getting-started.md); you don't need it for most code
   changes.

4. Make your changes and add tests.

5. Run the checks below.

6. Push and open a pull request.

## Development Checks

CI runs the unit suite, which needs no credentials:

```bash
pytest -q tests
```

Tests marked `integration`, `docker`, `network`, `llm` or `slow` are skipped
by default. `--run-integration` runs only those categories; `--run-all-tests`
runs everything, unit tests included. They need real GitHub and LLM
credentials, some need Docker and the agent-server image, and some spend money
on LLM calls; see [README_DEVELOPERS.md](./README_DEVELOPERS.md). Maintainers also run agentic
scenario tests in CI that fork pull requests cannot run; a maintainer will run
them for you if your change needs them.

| Path | What it covers |
|---|---|
| `tests/app/` | The daemon and runners: startup, trigger polling, coadvisor/cosolver handoff, run control, reset-repo, transcripts, telemetry |
| `tests/agents/` | Agent and model configuration, the condenser, LiteLLM wiring, plus integration harnesses with and without Docker |
| `tests/cli/` | The `sciencehands` CLI: `start`, `init`, settings files, health checks; the `*_live.py` files are integration tests |
| `tests/github/` | GitHub App token minting and GitHub thread formatting |
| `tests/team/` | Team overlays: scaffold install, `TEAM.md` rendering, the team-render workflow, issue-assignment sync, ruleset bypass |
| `tests/tools/` | Agent MCP tools: communication, research intake, team roster and discussion |
| `tests/viewer/` | The local prompt viewer |
| `tests/test_*.py` | GitHub host handling, and package paths after a non-editable install |

If you change the docs, build the site and check its links, as CI does:

```bash
uv sync --locked --group docs
zensical build --clean
python scripts/ci/check_docs_links.py site
```

If you change dependencies:

- Edit the range in `pyproject.toml`, run `uv lock`, and commit `uv.lock`
  with your change. CI fails if the lockfile is out of date.
- If the agent-server image is affected (`pyproject.toml`,
  `docker/requirements.in`, the ODR submodule commit or the base image),
  rerun `docker/lock-requirements.sh` and commit `docker/requirements.txt`.

## Style Guidelines

### Python

- Follow [PEP 8](https://peps.python.org/pep-0008/) and match the conventions
  of the surrounding code.
- Use type hints where they clarify intent.
- Document public functions, classes and modules.

### Commit Messages

- Imperative mood ("Add feature", not "Added feature")
- First line 72 characters or fewer
- Reference issues and pull requests after the first line

### Documentation

- Markdown, kept current with the code.
- New pages go under `docs/` and in the `nav` of `mkdocs.yml`.
- Link to source files by their GitHub URL, not by a relative path out of
  `docs/`; relative links outside `docs/` break on the published site.

## Guidelines for AI/LLM-Assisted Contributions

ScienceHands is itself a platform for AI agents, and AI tools are welcome
here. Agent-specific instructions for working on this repository are in
[AGENTS.md](./AGENTS.md).

- **Remain accountable for all your outputs and decisions.** Individuals
  remain fully responsible and accountable for the accuracy, quality,
  appropriateness, and consequences of their work. Use of AI does not transfer
  this responsibility to the AI model, agent, or other tool.
- **Understand your work.** Regardless of how code or a pull request was
  produced, authors must understand every change they propose. Review
  generated code line by line; it is your responsibility to ensure that it is
  correct and that it does not breach copyright. Test and validate
  AI-assisted code at a level appropriate to its impact, and make sure it is
  secure, maintainable, appropriately scoped and documented.
- **Disclose AI-generated or AI-assisted work.** If AI/LLM tools were
  primarily used to generate code or other content, say so in the pull
  request.
- **Use of AI to review pull requests.** Every pull request must be reviewed
  by a human, who is accountable for the review. An LLM review may be used in
  addition, but must not be the only review.
- **Proprietary or personal information.** Never send proprietary or personal
  information to code generators or AI tools. This includes unpublished data,
  credentials, private repository content, and internal hostnames or paths.
- **Be transparent, assume goodwill, and share what you learn.** Be open about
  relevant AI use, engage constructively with others, and share experiences
  and lessons learned with the project.

## Questions?

Open an issue with the `question` label.

Thank you for contributing!
