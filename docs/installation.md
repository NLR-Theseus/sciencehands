# Installation

This page takes you from a fresh clone to the first agent reply on a GitHub issue.
You run ScienceHands on your own machine. It watches one repository and answers there as
a GitHub App.

## 1. What you need

- **Docker**, installed and running. Agent sessions run in containers.
- **tmux**. Each agent session runs in its own tmux session.
  See [Installing tmux](https://github.com/tmux/tmux/wiki/installing).
- **GitHub CLI** (`gh`), logged in with `gh auth login`.
  See the [installation guide](https://github.com/cli/cli#installation).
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
  See [Model and condenser settings](agent-team-harness.md#model-and-condenser-settings).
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

??? note "Native Linux Docker setup"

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

ScienceHands acts on GitHub as a dedicated GitHub App (personal access tokens are not supported).

- **Create a new App:**
  ```bash
  sciencehands github-app create --org YOUR_ORG   # or omit --org for your personal account
  ```
  Click **Create GitHub App** in the browser page that opens, then install the App on your repository using the printed link.
- **Join your team's existing App:**
  ```bash
  sciencehands github-app join team-app.env --key ~/Downloads/<app>.<date>.private-key.pem
  ```

See [Bring your own GitHub App](github-app.md) for full details, required permissions, and manual registration.

## 5. Prepare the repository (1-click)

In your repository's **Settings**, you must **Turn on Discussions** (General → Features → Discussions). `sciencehands start` refuses to run while Discussions are off. Once the ScienceHands Team discussion appears, you can optionally pin it yourself (**Pin discussion** on its page).

??? note "Protect the default branch"

    Create a branch ruleset (Rules → Rulesets) that requires pull requests. Use a ruleset rather than a classic branch-protection rule so the Team Renderer App can bypass it.

??? note "Create the Team Renderer App (skip if `join` already configured your team's renderer app)"

    ```bash
    sciencehands github-app create --renderer --repo OWNER/REPO
    ```

    Click **Create GitHub App** and **Install** when prompted. See
    [The Team Renderer App](github-app.md#the-team-renderer-app) and
    [Ruleset bypass automation](github-app.md#ruleset-bypass-automation) if you need to reuse an
    existing renderer App or configure secrets/bypass rules by hand.

## 6. Interactively configure local runtime environment and check

Run the interactive setup once:

```bash
sciencehands init --repo OWNER/REPO
```

Enter any values not already configured, using the `master_key` from step 3 as the LLM
API key. `init` writes your host settings and `secrets.env`, installs the default team
(`SH_DEFAULT_TEAM_1`), and runs health checks against GitHub, Docker, LiteLLM, and the
MCP servers.

To re-run the health checks later without changing settings, use
`sciencehands doctor --repo OWNER/REPO`. See
[Settings and `sciencehands start`](app.md#settings-and-sciencehands-start) for how the
settings files, precedence, and `sciencehands config` work.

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
container starts. See [How does ScienceHands get triggered?](app.md#how-does-sciencehands-get-triggered) for label triggers, custom
mentions, and access control.

No reply? Run `sciencehands doctor --repo OWNER/REPO` and check the daemon's terminal.

## Next steps

- **Day-to-day operations** (`status`, `pause`, `stop`, `resume`, `reset-repo`, and `start` options): see [Running the app](app.md).
- **GitHub research guide**: Tips for using ScienceHands for a research project: see [GitHub research guide](github-research-guide.md)
- **Select a custom contributed team** (such as `SH_CFD_TEAM_0`): see [Changing the selected team](agent-team-harness.md#changing-the-selected-team).
- **GitHub Enterprise Server**: see [GitHub Enterprise Server](github-app.md#github-enterprise-server) for `SCIENCEHANDS_GITHUB_HOST` and self-hosted runner labels (`SCIENCEHANDS_TEAM_RUNS_ON`).
- **Custom agent-server images**: see [Agent-server image](app.md#agent-server-image).
- **Optional integrations** (Tavily web search for Open Deep Research, HPC via Superfacility API): see [Open Deep Research](tools.md#open-deep-research) and [HPC setup](tools.md#setup-and-auth).