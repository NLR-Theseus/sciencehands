# AGENTS.md

Instructions for coding agents (OpenHands, Copilot, Claude Code, Codex and
others) working on this repository. Humans follow the same rules; see
`README_DEVELOPERS.md` for the longer developer guide.

Not to be confused with the issue-scoped `.sciencehands/issue_<n>/AGENTS.md`
files that ScienceHands' own agents keep in the repositories they work on.

## Layout

- `sciencehands/`: the Python package. `app/` is the daemon and per-role
  runners, `agents/` the agent definitions and prompt templates, `tools/` the
  agent tools, `team/` the team overlay system, `viewer/` the prompt viewer,
  `cli.py` the `sciencehands` command.
- `thes_mcp/`: MCP servers. `thes_mcp/third_party/odr` is the
  `open-deep-research` submodule.
- `third_party/sciencehands-awesome-contrib`: submodule with team overlays.
- `docker/`: the agent-server image (`Dockerfile`, `build.sh`, and the locked
  `requirements.txt`).
- `docs/` and `mkdocs.yml`: the Zensical docs site.
- `tests/`: pytest suite, mirroring the package layout.

## Setup and tests

```bash
git submodule update --init --recursive
uv sync --locked              # add --group docs for the docs tools
source .venv/bin/activate
pytest -q tests
```

- `pytest -q tests` runs only unit tests and needs no credentials. Run it
  before proposing a change, and add or update tests for behavior you change.
- Tests marked for integration need `--run-integration`, real GitHub and LLM
  credentials, and some spend money on LLM calls. Don't run them unless asked.

## Dependencies

- Change ranges in `pyproject.toml`, then run `uv lock` and commit `uv.lock`
  with the change. CI installs with `uv sync --locked` and fails if the lock
  is out of date.
- The agent-server image installs from `docker/requirements.txt`. After
  changing `pyproject.toml`, `docker/requirements.in`, the ODR submodule
  commit or the base image, rerun `docker/lock-requirements.sh` and commit
  the result.
- Don't add a dependency the code doesn't import, and don't hand-edit
  either lockfile.

## Docs

Before changing anything under `docs/` or `mkdocs.yml`, check the build the
way CI does:

```bash
zensical build --clean
python scripts/ci/check_docs_links.py site
```

Link to source files by their GitHub URL, not a relative path out of `docs/`.

## Secrets

- Never commit or print `secrets.env`, `*.pem` keys, `litellm/config.yaml`,
  tokens, or LLM keys, and never copy them into the Docker build context.
- Use placeholders such as `OWNER/REPO` and `/path/to/...` in docs and
  examples, not real repositories, hostnames or home directories.
- See `SECURITY.md` for reporting a vulnerability or an exposed secret.

## Git and pull requests

- Stage files by name (`git add path/to/file`), not `git add .` or `-A`.
- Don't commit a submodule pointer change unless the change is about that
  submodule.
- Keep a pull request to one topic and fill in the pull request template:
  what changed, how you tested it, and whether AI tools were primarily used
  to produce it. A human must review the change line by line before it is
  proposed; see *Guidelines for AI/LLM-Assisted Contributions* in
  `CONTRIBUTING.md`.
