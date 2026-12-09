# Installation

This page takes you from a fresh clone to the first agent reply on a GitHub issue.
You run ScienceHands on your own machine. It watches one repository and answers there as
a GitHub App.

**Guided setup:** Install the prerequisites below and run this in the directory
where you want the new `sh/` checkout. `--repo` is the repository the agents
will work on, **not** the repository the installer clones.

Once the installer is public on `main`, download it without credentials using `curl`.
Run it with Bash, not `sh`. Setup still uses your `gh` login for the target repository.

```bash
set -o pipefail
curl -fsSL --proto '=https' --proto-redir '=https' \
  https://raw.githubusercontent.com/NLR-Theseus/sciencehands/main/install.sh |
  bash -s -- --repo OWNER/REPO
```

For an internal ScienceHands repository, use the authenticated download instead:

```bash
set -o pipefail
gh api --hostname github.com -H 'Accept: application/vnd.github.raw+json' \
  repos/NLR-Theseus/sciencehands/contents/install.sh |
  bash -s -- --repo OWNER/REPO
```

This uses your GitHub CLI login to download the installer, including when
ScienceHands is internal. Run it in a terminal so you can answer the prompts.
It refuses to overwrite an existing `sh/`. If you've already cloned ScienceHands,
skip the download and run the checkout's installer:

```bash
./install.sh --repo OWNER/REPO
```

Add `--org YOUR_ORG` to create Apps under an organization instead of your personal account.
For GitHub Enterprise Server, log in to that host and append `--host github.example.com`
to either installer command above. From an existing checkout, the equivalent is:

```bash
gh auth login --hostname github.example.com
./install.sh --host github.example.com --repo OWNER/REPO
```

Use an App installed on that same host. Have your self-hosted Actions runner label
ready for `init` and use an Enterprise-capable agent-server image (see
[GitHub Enterprise Server](github-app.md#github-enterprise-server)).
The installer checks Discussions using your active `gh` login. If they're off and you
have admin access, it asks before enabling them; if they're already on, it changes nothing.
After installing dependencies, choose **existing** (the default) to reuse a running proxy.
Enter its config file path to save `SCIENCEHANDS_LITELLM_CONFIG` for `init` and `doctor`,
or press Enter to leave the setting unchanged if you don't have the file. This does
not start a proxy or change its endpoint; `LLM_BASE_URL` is configured in `init`.
Choose **new** to prepare a local config from the example if needed, review it, and
launch the proxy in tmux. The installer then walks you through App setup and `init`,
and offers to start the daemon.
Provider configuration, browser approvals, and merging the setup PR remain yours.
To run the steps individually, follow the guide below.

## 1. What you need

- **Docker**, [installed](https://docs.docker.com/get-started/get-docker/) and running. Agent sessions run in containers.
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
(`thes_mcp/third_party/odr`) and the community-contributed agent teams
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
uv sync --locked --extra proxy
source .venv/bin/activate
```

This installs ScienceHands and the LiteLLM proxy in `.venv` using the versions in
`uv.lock`. Include `--extra proxy` on future syncs to keep the proxy dependencies installed.

## 3. Start the LiteLLM proxy

ScienceHands sends every LLM request through a local [LiteLLM](https://docs.litellm.ai/)
proxy, which holds your provider keys.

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
.venv/bin/litellm --config litellm/config.yaml
```

It listens on port 4000. If it fails with `Name or service not known`, add
`--host localhost`.

??? note "Native Linux Docker setup"

    **On native Linux Docker** (not Docker Desktop), containers can't reach the host's
    `localhost` or resolve `host.docker.internal`. With rootful Docker, bind the proxy to the
    Docker bridge gateway instead, which also keeps it off your network:

    ```bash
    .venv/bin/litellm --config litellm/config.yaml --host 172.17.0.1
    ```

    Find your gateway address with
    `docker network inspect bridge --format '{{(index .IPAM.Config 0).Gateway}}'`.
    `sciencehands init` detects this setup and offers the matching proxy URL. With rootless
    Docker, use a proxy URL that both the host and containers can reach.

??? note "Using a remote LiteLLM service instead"

    You can skip the local proxy and use a LiteLLM proxy that someone else runs. In step 6,
    give `sciencehands init` that service's URL, your API key for it, and a model as
    `litellm_proxy/<name>`. The default roles ask for `gpt-5.4` and `gpt-5-mini` by name,
    which a local proxy can alias to any model but a remote service can't. If it doesn't
    serve those names, set your own models in the roles
    ([Model and condenser settings](agent-team-harness.md#model-and-condenser-settings)).

    The trade-off: ScienceHands gives this API key to every agent container, and anyone who
    can trigger the agents can steer them. With a local proxy, that key works only against
    the proxy on your machine. With a remote service, it is your own key and works from
    anywhere, so use one you can revoke, ideally with a spending limit.


## 4. Get a GitHub App

ScienceHands acts on GitHub as a dedicated GitHub App (personal access tokens are not supported).

- **Create a new App:**
  ```bash
  sciencehands github-app create --org YOUR_ORG   # or omit --org for your personal account
  ```
  Click **Create GitHub App** in the browser page that opens, then install the App on your repository using the printed link.
- **Join your organization's existing App:**
  ```bash
  sciencehands github-app join team-app.env --key ~/Downloads/<app>.<date>.private-key.pem
  ```

See [Set up the GitHub App](github-app.md) for full details, required permissions, and manual registration.

## 5. Prepare the repository (1-click)

Enable **Settings → General → Features → Discussions**, or run
`gh repo edit OWNER/REPO --enable-discussions` as a repository administrator.
`sciencehands start` refuses to run while Discussions are off. Once the ScienceHands Team discussion appears, you can optionally pin it yourself (**Pin discussion** on its page).

??? note "Protect the default branch"

    Create a branch ruleset (Rules → Rulesets) that requires pull requests. Use a ruleset rather than a classic branch-protection rule so the Team Renderer App can bypass it.

??? note "Reuse or create the Team Renderer App"

    To reuse an existing renderer, answer **No** to creating a new one. If its
    installation already covers your repo, leave the installation ID blank. If the
    installation covers only selected repos and yours isn't included, enter the
    **installation ID** from the renderer's **Configure** URL (not the App ID).
    The installer asks before granting that installation access to the named repo.
    If your account can't grant access, ask the installation owner to add the repo.
    If the App exists but isn't installed on the account yet, install the existing App
    through GitHub instead. Separately, make sure the repo can access the
    `TEAM_RENDER_APP_ID` and `TEAM_RENDER_APP_PRIVATE_KEY` Actions secrets.

    To create a new renderer instead:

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

Failed health checks appear between blank lines and in red in interactive terminals.
Set `NO_COLOR=1` to disable color.

The LLM check sends one small completion from the agent container for each distinct
model and condenser used by the installed team, including identity and sub-agent
overrides, as well as the global model. These requests may incur provider charges.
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
- **Running a research project**: Tips for using ScienceHands for a research project: see [Running a research project](github-research-guide.md)
- **Select a custom contributed team**: see [Changing the selected team](agent-team-harness.md#changing-the-selected-team).
- **GitHub Enterprise Server**: see [GitHub Enterprise Server](github-app.md#github-enterprise-server) for `SCIENCEHANDS_GITHUB_HOST` and self-hosted runner labels (`SCIENCEHANDS_TEAM_RUNS_ON`).
- **Custom agent-server images**: see [Agent-server image](app.md#agent-server-image).
- **Optional integrations** (Tavily web search for Open Deep Research, HPC via Superfacility API): see [Open Deep Research](tools.md#open-deep-research) and [HPC setup](tools.md#setup-and-auth).