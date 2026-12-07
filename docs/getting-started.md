# Getting started

This page takes you from a fresh clone to the first agent reply on a GitHub issue.
You run ScienceHands on your own machine. It watches one repository and answers there as
a GitHub App.

## 1. What you need

- **Docker**, installed and running. Agent sessions run in containers.
- **tmux**. Each agent session runs in its own tmux session.
  See [Installing tmux](https://github.com/tmux/tmux/wiki/installing).
- **GitHub CLI** (`gh`), logged in with `gh auth login`.
  See the [installation guide](https://cli.github.com/manual/installation).
- **uv**. See the [uv installation guide](https://docs.astral.sh/uv/getting-started/installation/).
- **An LLM provider** that LiteLLM can reach, such as OpenAI, Anthropic or AWS Bedrock,
  and its API key.
- **A GitHub repository** you administer, to try it on.

## 2. Install ScienceHands

Clone the repository with its submodules. They hold the Open Deep Research MCP server
(`thes_mcp/third_party/odr`) and the contributed agent teams
(`third_party/sciencehands-awesome-contrib`).

```bash
git clone --recurse-submodules https://github.com/NLR-Theseus/sciencehands.git
cd sciencehands
```

If you already cloned without them:

```bash
git submodule update --init --recursive
```

Install the package with Python 3.12 or 3.13, and activate the environment:

```bash
uv sync --locked
source .venv/bin/activate
```

`uv sync --locked` installs the exact versions in `uv.lock`, the set CI tests. The
`sciencehands` command is now on your PATH whenever the environment is active.

## 3. Start the LiteLLM proxy

ScienceHands sends every LLM request through a local [LiteLLM](https://docs.litellm.ai/)
proxy, which holds your provider keys. Install the version ScienceHands is tested with:

```bash
uv tool install --with python-multipart "litellm[proxy]==1.81.16"
```

Upgrade it on purpose rather than taking the newest release. If you installed LiteLLM
before without `python-multipart`, or at another version, add `--force` to reinstall.

Copy the example config. Your copy is gitignored, so your keys stay out of the repo:

```bash
cp litellm/example.config.yaml litellm/config.yaml
```

Edit `litellm/config.yaml`:

- **Add your provider** under `model_list`. Each `model_name` is the alias agents ask
  for, and `litellm_params` says where it goes. See LiteLLM's
  [provider list](https://docs.litellm.ai/docs/providers) for the parameters each
  provider needs.
- **Keep the aliases `gpt-5.4` and `gpt-5-mini`**, or change the roles that use them.
  The default roles ask for those two names. An alias can point at any provider's model.
  See [Model and condenser settings](sciencehands/agent.md#model-and-condenser-settings).
- **Set `general_settings.master_key`** to a key you choose, such as `sk-` followed by a
  random string. You give the same key to ScienceHands in step 6. It is empty in the
  example; ScienceHands' own default for this key is `sk-1234`.

Delete the example entries you don't use. Then start the proxy in its own terminal (or
tmux window) from the repository root, and leave it running:

```bash
litellm --config litellm/config.yaml
```

It listens on port 4000. If it fails with `Name or service not known`, add
`--host localhost`.

**On native Linux Docker** (not Docker Desktop), containers can't reach the host's
`localhost` or resolve `host.docker.internal`. With rootful Docker, bind the proxy to the
Docker bridge gateway instead, which also keeps it off your network:

```bash
litellm --config litellm/config.yaml --host 172.17.0.1
```

Find your gateway address with
`docker network inspect bridge --format '{{(index .IPAM.Config 0).Gateway}}'`.
`sciencehands init` detects this setup and offers the matching proxy URL. With rootless
Docker, use a proxy URL that both the host and containers can reach.

## 4. Get a GitHub App

ScienceHands' agents always act as a GitHub App, a bot identity of their own. Personal
access tokens are not supported: with one, the agents would act as that person, under
their name.

**No App yet?** Create one under your organization or your personal account:

```bash
sciencehands github-app create --org YOUR_ORG   # or leave out --org for your personal account
```

Your browser opens a pre-filled GitHub page. Click **Create GitHub App**. The command
saves the App's private key and settings to `~/.config/sciencehands/.env`, then prints a
link to install the App. Install it on your repository.

**Your team already has an App?** Ask someone already set up for its settings
(`sciencehands github-app share`) and a private key made for you, then:

```bash
sciencehands github-app join team-app.env --key ~/Downloads/<app>.<date>.private-key.pem
```

See [Bring your own GitHub App](sciencehands/github-app.md) for the permissions it asks
for, installing it, and registering it by hand.

## 5. Prepare the repository

Do these once per repository, in its **Settings**:

1. **Turn on Discussions** (General → Features → Discussions). The agent team keeps its
   roster in a Team discussion. `sciencehands start` refuses to run while Discussions
   are off. GitHub's API can't pin discussions, so once the Team discussion appears,
   pin it yourself (**Pin discussion** on its page) to keep it at the top.
2. **Protect the default branch** with a branch ruleset (Rules → Rulesets) that requires
   pull requests. Agent work then lands through reviewed pull requests, not direct pushes.
   Use a ruleset, not a classic branch-protection rule: only a ruleset has a bypass list
   the Team Renderer App below can join. See
   [Ruleset bypass automation](sciencehands/app.md#ruleset-bypass-automation).

Then set up the **Team Renderer App**. Team management needs this second App: a GitHub
Action uses it to commit generated team files (`TEAM.md`, `team.json`) to the protected
branch and to update the pinned discussion. Nothing else can bypass branch protection.

```bash
sciencehands github-app create --renderer --repo OWNER/REPO
```

Click **Create GitHub App**, then **Install**, in the pages it opens. The command then
stores the App's credentials as Actions secrets, adds the App to the bypass list of the
rulesets that require pull requests, and records `SCIENCEHANDS_TEAM_RENDER_APP_ID` in your
settings. You need admin on the repository for those steps. If you joined a team App that
already has a Team Renderer, `join` set its id for you and you can skip this.

## 6. Configure and check

Run the setup once:

```bash
sciencehands init --repo OWNER/REPO
```

It asks for anything not already set: the GitHub host, the App's Client ID, key path and
slug, then the LLM model, proxy URL and API key. For the API key, enter the
`master_key` from step 3. The proxy URL is as seen from inside a container; the default,
`http://host.docker.internal:4000/`, reaches the proxy on your machine; on native Linux
Docker, `init` offers the bridge-gateway URL instead (see step 3).

`init` writes host settings to `~/.config/sciencehands/.env` (mode 600) and the settings
agents need to `secrets.env` in the repository root. It offers to initialize missing
submodules and installs the default agent team, `SH_DEFAULT_TEAM_0`. It ends with health
checks: the App can reach and write to the repository, the agent-server image is present
(it is pulled if not), the LLM answers a test request from inside that image, and the MCP
servers start.

Run the same checks later, without changing anything:

```bash
sciencehands doctor --repo OWNER/REPO
```

`sciencehands config show` prints every setting, its value (secrets masked), and where it
came from. Settings exported in your shell override the file.

## 7. Start and say hello

```bash
sciencehands start --repo OWNER/REPO
```

`start` checks your settings, tmux and Docker, then runs the daemon in this terminal.
Keep it open.

On a fresh repository, the first `start` opens a `sciencehands/team-setup` pull request.
**Merge it.** GitHub only runs workflows from the default branch, so until it is merged
the pinned team discussion and the generated team files stay inactive, and the daemon
keeps printing a reminder. Mentions are answered either way.

Now open an issue on the repository, or comment on one, with `@sciencehands` in the text:

```text
@sciencehands What is in this repository so far?
```

The daemon polls the repository, starts an agent session, and the agent replies in the
issue as your App's bot, `<slug>[bot]`. The first reply can take a few minutes while the
container starts.

The trigger is the text `@sciencehands`, whatever your App's slug is. Matching ignores
case. Adding the `sciencehands` label to an issue also triggers it. To use a different
mention, set `SCIENCEHANDS_MENTION` in your settings file. See
[Trigger model](sciencehands/app.md#trigger-model).

No reply? Run `sciencehands doctor --repo OWNER/REPO` and check the daemon's terminal.

## 8. Day to day

`start` holds its terminal, so run these from another one:

```bash
sciencehands status --repo OWNER/REPO   # control mode and sessions
sciencehands pause  --repo OWNER/REPO   # agents finish the current step, then hold
sciencehands stop   --repo OWNER/REPO   # stop agent activity now
sciencehands resume --repo OWNER/REPO
```

Add `--issue N` to `pause`, `stop` or `resume` to act on one issue's agent only. A paused
agent continues where it was. A stopped agent keeps its conversation but restarts from
the default branch, so anything it had not pushed is lost. See
[Run control](sciencehands/app.md#run-control-pause-stop-resume).

To wipe a repository back to a blank slate with a fresh team-setup pull request:

```bash
sciencehands reset-repo --repo OWNER/REPO
```

It lists what it will destroy and asks before doing it. See
[Resetting a repo](sciencehands/app.md#resetting-a-repo).

Other `start` options:

- `--with-simulated-research-advisor` also runs a simulated human advisor beside the
  daemon.
- Flags `start` doesn't know go to the daemon, for example `--agent-role`,
  `--clear-sessions` and `--dry-run`. See
  [Settings and `sciencehands start`](sciencehands/app.md#settings-and-sciencehands-start).

`scripts/run_app.sh` is deprecated; use `sciencehands start`.

## Using a contributed team

`init` installs the default team, `SH_DEFAULT_TEAM_0`. Other teams come from the
[sciencehands-awesome-contrib](https://github.com/NLR-Theseus/sciencehands-awesome-contrib)
submodule, for example `SH_CFD_TEAM_0` for computational fluid dynamics. To use one, set
it in `~/.config/sciencehands/.env` and restart `sciencehands start`; the daemon installs
it at startup:

```bash
SCIENCEHANDS_TEAM='SH_CFD_TEAM_0'
```

`SH_CFD_TEAM_1` is a leaner variation of the same team. A team can need more than the
default: models of its own in the LiteLLM proxy, or an HPC connection for its
simulations. The contrib repository's README describes its teams. See
[Team overlay system](sciencehands/overlay-system.md) for how a team is installed.

## Not on github.com?

For GitHub Enterprise Server, set `SCIENCEHANDS_GITHUB_HOST` to your host (for example
`github.example.com`). `sciencehands init` asks for it first, and
`github-app create --host` accepts it too. Register the App on that instance. API calls,
clone URLs and `gh` commands all follow the setting, on your machine and in agent
containers.

Enterprise Server has no GitHub-hosted runners, so also set `SCIENCEHANDS_TEAM_RUNS_ON` to
the label of your own runners (for example `[self-hosted, linux]`). The team-render
workflow uses that label instead of `ubuntu-latest`. `init` asks for it when the host is
not github.com. See [GitHub Enterprise Server](sciencehands/github-app.md#github-enterprise-server).

## Agent-server image

Sessions run in a pre-built image. Its version is set in `sciencehands/settings.py`, so
you don't need to configure it. To use another image, set:

```bash
export SCIENCEHANDS_AGENT_SERVER_IMAGE='ghcr.io/nlr-theseus/agent-server-source-theseus:<VERSION>'
```

If the published image doesn't run on your platform, build it locally from the repository
root and point `SCIENCEHANDS_AGENT_SERVER_IMAGE` at the result:

```bash
bash docker/build.sh
```

See [docker/README.md](https://github.com/NLR-Theseus/sciencehands/blob/main/docker/README.md).

## Running one agent locally

The daemon always runs agent sessions in Docker containers, from the agent-server image,
which already includes Open Deep Research (ODR).

For development, you can run a single agent in your own Python process instead, with
`tests/agents/sciencehandsagents_default_no_docker.py`. It uses the `default_no_docker`
execution environment, which starts the MCP servers with local Python. There, ODR needs
its own virtual environment in the submodule:

```bash
cd thes_mcp/third_party/odr
uv venv
uv pip install --python .venv/bin/python -e .
cd -
```

The `--python` flag matters: with the ScienceHands environment from step 2 active,
a plain `uv pip install` would install ODR there instead.

Without that venv, ODR tool calls fail with
`thes_mcp/third_party/odr/.venv/bin/python: No such file or directory`. See
[SETUP_FOR_SCIENCEHANDS.md](https://github.com/NLR-Theseus/open-deep-research/blob/main/SETUP_FOR_SCIENCEHANDS.md)
for ODR's own settings.

## Optional integrations

- **Web search for ODR**: ODR searches the web with Tavily by default. Set
  `TAVILY_API_KEY` in `secrets.env`.
- **HPC**: see the
  [HPC MCP server guide](https://github.com/NLR-Theseus/sciencehands-awesome-contrib/blob/main/mcp/hpc/README.md).
  `init` offers the Superfacility API settings.

`init` leaves keys it didn't write alone, so you can add these by hand. The template
[`template.secrets.env_`](https://github.com/NLR-Theseus/sciencehands/blob/main/template.secrets.env_)
lists them. Keep host-only tokens out of `secrets.env`: every agent can read it.
