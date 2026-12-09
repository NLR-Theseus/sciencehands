# Provided Science Tools

ScienceHands ships with two science-focused MCP servers: **Open Deep Research** for
multi-source literature reviews and a custom **HPC server** for running Slurm jobs on
NERSC Perlmutter (via the Superfacility API) or any Slurm cluster reachable over
SSH.

## Open Deep Research

- **Server name:** `odr`
- **Implementation:** `thes_mcp/third_party/odr/mcp_server.py` (git submodule,
  [NLR-Theseus/open-deep-research](https://github.com/NLR-Theseus/open-deep-research))

This server wraps the Open Deep Research LangGraph workflow as a single MCP
tool. It runs as a subprocess, reads search/limit defaults from `config.yaml`
in the submodule, and inherits the resolved ScienceHands LLM settings: research
and final reporting use the agent's model, while summarization and compression
use its condenser model (falling back to the agent model when no condenser is
configured).

**Configuration:** Put `LLM_API_KEY`, `LLM_BASE_URL`, and `TAVILY_API_KEY` in
`secrets.env` (not `.env`). In Docker, ODR reads `/run/secrets/secrets.env`;
locally it reads `$SCIENCEHANDS_HOME/secrets.env`. All model aliases route
through your LiteLLM proxy (`OPENAI_API_KEY` and `OPENAI_BASE_URL` are not
used). See
[SETUP_FOR_SCIENCEHANDS.md](https://github.com/NLR-Theseus/open-deep-research/blob/main/SETUP_FOR_SCIENCEHANDS.md)
for standalone setup and submodule virtualenv notes.

| Tool | What it does | Key inputs |
|---|---|---|
| `odr_conduct_deep_research` | Runs a multi-source research sweep and returns a Markdown report with citations (does not write files to disk). | `query` (required), optional `num_sections`, `max_researcher_iterations`, `max_react_tool_calls`, `max_concurrent_research_units`, `max_academic_search_results`, `max_results_per_source` |

Use `max_researcher_iterations` to limit the supervisor's research rounds.
Use `max_react_tool_calls` to limit each researcher's rounds of tool calls before it summarizes its findings.

## HPC MCP server

- **Server name:** `hpc`
- **Implementation:** [mcp/hpc](https://github.com/NLR-Theseus/sciencehands-awesome-contrib/tree/main/mcp/hpc) in `sciencehands-awesome-contrib`
  (installed to `thes_mcp/third_party/hpc/mcp_server.py` by team overlays)

Exposes Slurm operations on an HPC login node behind two selectable backends:

- **`HPC_BACKEND=sfapi` (default):** NERSC Perlmutter via the Superfacility API
  (`sfapi_client`).
- **`HPC_BACKEND=ssh`:** plain SSH + SFTP (`paramiko`) to any Slurm login node
  (such as Purdue Anvil or NLR Kestrel).

See the
[HPC MCP server README](https://github.com/NLR-Theseus/sciencehands-awesome-contrib/tree/main/mcp/hpc)
for full setup and backend details.

### Setup and auth

Add the backend settings to `secrets.env` (for SFAPI, `sciencehands init` can
also prompt for them):

**SFAPI backend (NERSC Perlmutter, default):**

```bash
HPC_BACKEND=sfapi
# SFAPI key directory from iris.nersc.gov -> Profile -> Superfacility API Clients
# (should contain clientid.txt and priv_key.pem)
SFAPI_KEY_PATH=~/.superfacility/<your_key_dir>
# Or, if pointing directly at a PEM file:
# SFAPI_CLIENT_ID=<client-id>
# SFAPI_SYSTEM=perlmutter

# Slurm defaults surfaced by hpc_user_info
NERSC_ACCOUNT=mXXXX
NERSC_QOS=debug
NERSC_CONSTRAINT=gpu
# NERSC_PARTITION=

# Optional behind corporate TLS inspection
# CORPORATE_SSL_PATH=/path/to/corporate-ca.pem
```

**SSH backend (any Slurm cluster):**

```bash
HPC_BACKEND=ssh
SSH_HOST=<login-node-hostname>
SSH_USER=<username>
SSH_KEY_PATH=/work/ssh/id_rsa          # default inside container
# SSH_KNOWN_HOSTS=                     # optional
# SSH_KEY_PASSPHRASE=                  # or SSH_KEY_PASSPHRASE_FILE=
HPC_SCRATCH=/path/to/scratch/<user>    # scratch root reported by hpc_user_info

# Slurm defaults surfaced by hpc_user_info (set only what your cluster needs)
NERSC_ACCOUNT=<allocation>
NERSC_PARTITION=<partition>
# NERSC_CONSTRAINT=
# NERSC_QOS=
```

`SSH_KEY_PATH` is read inside the agent container. The runner copies the host's
`/work/ssh` directory to the same path in the container if it exists. For the
example above, place the cluster key at `/work/ssh/id_rsa` on the host. If you
choose a path outside `/work/ssh`, make the key available at that path inside
the container yourself; setting the variable alone does not copy the file.

### Available tools

| Tool | What it does | Typical inputs |
|---|---|---|
| `hpc_user_info` | Resolves user info, `$SCRATCH`, and Slurm defaults. | none, or account/site query |
| `hpc_module_avail` | Queries available environment modules. | module keyword or partial name |
| `hpc_write_file` | Writes a file to the remote HPC filesystem. | remote target path and file contents |
| `hpc_upload_file` | Copies an existing file from the agent container to the cluster. | `local_path` (source), `remote_path` (destination) |
| `hpc_download_file` | Copies a cluster file into the agent container. | `remote_path` (source), `local_path` (destination); set `binary=true` for binary files |
| `slurm_submit` | Submits a Slurm job script. | path to remote job script |
| `slurm_status` | Checks the status of a submitted Slurm job. | job ID |
| `slurm_command` | Runs a short remote shell command (`squeue`, `sacct`, `tail`, etc.). | shell command string |

## Corporate CA certificates

Behind a corporate proxy or TLS inspection, set `CORPORATE_SSL_PATH` in
`secrets.env` to an absolute host path (for example
`export CORPORATE_SSL_PATH="/Users/you/corporate-ca.pem"`, readable by container
UID 10001 — mode `0644` for a CA-only bundle with no private keys).

The runner bind-mounts that file read-only at the same path inside each agent
container, and both **ODR** and the **HPC server** merge it with Python's
default CA roots at startup. Restart existing agent containers after changing
the path.

??? note "Testing corporate CA + ODR inside Docker"

    To verify a real ODR academic-search call and arXiv PDF download through
    your LiteLLM proxy and corporate CA (spends LLM credits; no Tavily key
    needed):

    ```bash
    .venv/bin/python -m pytest tests/agents/test_odr_docker_ca.py --run-integration -s
    ```

    Useful overrides: `SCIENCEHANDS_AGENT_SERVER_IMAGE`, `ODR_CA_TEST_SECRETS`,
    `ODR_CA_TEST_CERTIFICATE`, `ODR_CA_TEST_BASE_URL` (default
    `http://host.docker.internal:4000/v1`), and `ODR_CA_TEST_MODEL` (default
    `gpt-5-mini`).
