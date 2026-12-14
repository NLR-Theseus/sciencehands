# ScienceHands Test Suite

## Running Unit Tests (Default)

By default, `pytest` runs only hermetic unit tests and excludes tests marked `integration`, `docker`, `network`, `llm`, or `slow` (see `tests/conftest.py` and `pyproject.toml`):

```bash
pytest tests/
```

Pass `tests/` explicitly so `pytest` does not collect third-party submodule test suites under `third_party/` or `thes_mcp/third_party/`.

## Running Live / Integration / Paid Tests

Integration tests exercise Docker containers, `tmux` sessions, real GitHub repositories, a live LiteLLM proxy, and (for the HPC test) NERSC/SSH login nodes. Running them incurs real LLM token costs and creates/closes test issues and branches on the target sandbox repositories.

### Prerequisites

- **Tools:** `docker` (running daemon), `tmux`, `gh` (authenticated via `gh auth login`), and the project virtualenv (`.venv`).
- **Submodules:** `git submodule update --init --recursive` (required for `thes_mcp/third_party/odr` and `third_party/sciencehands-awesome-contrib`).
- **LiteLLM proxy:** running locally (for example on port `4000`, reachable from Docker containers as `http://host.docker.internal:4000/`).
- **Agent-server image:** either a published tag (e.g. `ghcr.io/nlr-theseus/agent-server-source-theseus:0.1.0-alpha`) or a local build from this checkout:
  ```bash
  AGENT_SERVER_TAG=local-dev bash docker/build.sh
  ```
- **Credentials (not committed to git):**
  - `~/.config/sciencehands/.env` containing your GitHub App configuration (`SCIENCEHANDS_GH_APP_CLIENT_ID`, `SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH`). Because `tests/conftest.py` isolates `~/.config/sciencehands/.env` from unit tests, source it into your shell when running live tests.
  - A `secrets.env` file containing your `LLM_API_KEY` (and optional `CORPORATE_SSL_PATH`, `SFAPI_KEY_PATH` / `NERSC_ACCOUNT` / `SSH_HOST` for the ODR CA and HPC MCP live tests).

### Sandbox Repositories & Destructive Opt-In Gates

Live GitHub tests default to two private `NLR-Theseus` sandbox repositories configured in `tests/live_support.py`:

- **Primary sandbox repo:** `NLR-Theseus/sciencehands-github-integration-tests` (open test issue `#1`, Discussions enabled). Override with `SCIENCEHANDS_LIVE_GH_REPO`, `SCIENCEHANDS_LIVE_GH_ISSUE`, and `REPO`.
- **Destructive / second sandbox repo:** `NLR-Theseus/sciencehands-github-integration-tests-destructive` (used by `test_repository_reset_live.py` and `test_repository_isolation_live.py`). Override with `SCIENCEHANDS_LIVE_RESET_REPO` and `SCIENCEHANDS_LIVE_GH_SECOND_REPO`.

Contributors outside `NLR-Theseus` without access to those private defaults will see those tests skip automatically unless they point the env vars above at their own writable test repositories.

Destructive or mutating scenarios are additionally gated behind explicit opt-in flags:

- `SCIENCEHANDS_LIVE_ALLOW_ISSUE_MUTATION=YES` — allows temporarily closing and reopening the test issue (`test_reset_conversation_live.py`).
- `SCIENCEHANDS_LIVE_ALLOW_REPO_RESET=YES` — allows force-wiping git history on `SCIENCEHANDS_LIVE_RESET_REPO` (`test_repository_reset_live.py`).
- `SCIENCEHANDS_LIVE_ALLOW_MULTI_REPO_CLEAR=YES` — enables the two-repository clear isolation test (`test_repository_isolation_live.py`).

### Full Live / Integration Command

From the repository root, with your virtualenv activated and LiteLLM proxy running on port `4000`:

```bash
set -a
source "$HOME/.config/sciencehands/.env"
source /path/to/secrets.env
set +a

export VIRTUAL_ENV="$(pwd)/.venv"
export PATH="$VIRTUAL_ENV/bin:$PATH"

GH_TOK="${GH_TOKEN:-$(gh auth token)}"

GH_TOKEN="$GH_TOK" \
GITHUB_TOKEN="$GH_TOK" \
LLM_API_KEY="${LLM_API_KEY:-<REDACTED_LLM_API_KEY>}" \
LLM_MODEL="litellm_proxy/<MODEL_NAME>" \
LLM_BASE_URL="http://host.docker.internal:4000/" \
SCIENCEHANDS_AGENT_SERVER_IMAGE="ghcr.io/nlr-theseus/agent-server-source-theseus:local-dev" \
SCIENCEHANDS_LIVE_ALLOW_REPO_RESET="YES" \
SCIENCEHANDS_LIVE_ALLOW_MULTI_REPO_CLEAR="YES" \
SCIENCEHANDS_LIVE_ALLOW_ISSUE_MUTATION="YES" \
HPC_MCP_TEST_SECRETS="/path/to/secrets.env" \
pytest tests/ --run-integration -v --tb=short
```

To run **only non-destructive** live tests, omit `SCIENCEHANDS_LIVE_ALLOW_REPO_RESET` and `SCIENCEHANDS_LIVE_ALLOW_MULTI_REPO_CLEAR`.

To run **all tests** (unit + integration) in one pass, replace `--run-integration` with `--run-all-tests`.
