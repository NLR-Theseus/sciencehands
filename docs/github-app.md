# Set up the GitHub App

ScienceHands acts on GitHub as a **GitHub App**. A self-hosted daemon polls your repositories, and the agents comment, push branches and open pull requests as `<your-app>[bot]`.

One App can serve every ScienceHands repository in an organization: it is created once,
installed on each repository, and each team lead who runs ScienceHands gets their own
private key. There are two ways to set up one:

- **Your organization already has a ScienceHands App:** [join it](#join-your-organizations-app)
  with its settings and a private key of your own. No App to create, no special GitHub role.
- **It doesn't yet:** [create one](#create-the-app-with-one-command) under the account that
  owns the repositories: your organization (`--org YOUR_ORG`), or your personal account for
  your own repositories.

An App is required. A personal access token is not supported: the agents would act as that
person, under their name, and could not be told apart from them.

## Join your organization's App

To run ScienceHands as your organization's App you need two things from someone already set up:
the App's **settings**, which are not secret, and a **private key** made for you.

**The person already set up:**

1. Print the App's settings and send them (they contain no key or token):

    ```bash
    sciencehands github-app share > team-app.env
    ```

    `share` prints the App in **your** settings. If those point at a different App, such
    as a personal test App, write the file by hand instead. Every value is public: the
    Client ID comes from `gh api apps/APP_SLUG --jq .client_id`, and the renderer's App ID
    from `gh api apps/RENDERER_SLUG --jq .id`.

    ```env
    SCIENCEHANDS_GITHUB_HOST='github.com'
    SCIENCEHANDS_GH_APP_CLIENT_ID='<Client ID>'
    SCIENCEHANDS_APP_SLUG='<APP_SLUG>'
    SCIENCEHANDS_TEAM_RENDER_APP_ID='<renderer App ID>'
    ```

2. Generate a private key for the newcomer on the App's settings page (`share` prints the
   link): **Private keys → Generate a private key**. Only organization owners and App
   managers can do this; GitHub has no API for it. Make **one key per person**, so any key
   can be deleted later without affecting anyone else, and send it securely, never in a
   public channel: whoever holds it can act as the App.

**The newcomer:**

```bash
sciencehands github-app join team-app.env --key ~/Downloads/<app>.<date>.private-key.pem
```

`join` takes the App settings from the file (host, Client ID, slug, runner label, and, if
present, the Team Renderer App ID), and ignores unknown keys. It asks GitHub whether the key
belongs to that App, copies the key next to your settings file with mode 600, and writes the
settings, the same file `sciencehands init` writes. Pass `-` instead of a file to paste the
settings in. Then:

```bash
sciencehands github-app check --repo OWNER/REPO
```

The App must be installed on that repository; if it is not, ask an organization owner to add
it ([Install it on your repositories](#install-it-on-your-repositories)). You do not need to
be an owner or an App manager yourself.

## Create the App with one command

```bash
sciencehands github-app create --org YOUR_ORG      # owned by an organization
sciencehands github-app create                     # owned by your personal account
```

This uses GitHub's [App manifest flow](https://docs.github.com/en/apps/sharing-github-apps/registering-a-github-app-from-a-manifest):

<video src="../assets/screenshots/github-app-create.mp4" autoplay loop muted playsinline controls width="100%" aria-label="Running sciencehands github-app create opens GitHub's pre-filled Create GitHub App page"></video>

1. Your browser opens GitHub's "Create GitHub App" page, already filled in with the name and
   the [permissions below](#what-the-app-needs). Review it and click **Create GitHub App**.
   App names are unique across the whole GitHub instance, not per account. When another
   account's public App already has the default name, the command adds your account name
   (`ScienceHands OWNER`; with `--renderer`, `ScienceHands Renderer OWNER` when the full name
   would pass GitHub's 34-character limit). A private App's
   name can't be checked beforehand: if GitHub says the name is taken, change it there, or pass
   `--name`.
2. GitHub sends you back to the command, which listens on `127.0.0.1` only and accepts only
   the reply to the request it started.
3. The command saves the App's private key next to your settings file
   (`~/.config/sciencehands/<slug>.private-key.pem`, mode 600), and writes its Client ID, key
   path, slug and GitHub host into the settings file, the same one `sciencehands init`
   writes. Pass `--env-file FILE` to write a different file.
4. It prints the link to [install the App](#install-it-on-your-repositories).

On GitHub Enterprise Server, set `SCIENCEHANDS_GITHUB_HOST` first or pass `--host`; see
[Enterprise Server](#github-enterprise-server).

## What the App needs

These are the repository permissions ScienceHands uses, and nothing more. The App needs no
organization or account permissions, no webhook (ScienceHands polls; it never receives
events), and no user authorization (OAuth).

| Permission | Access | What uses it |
|---|---|---|
| Metadata | Read | Always granted. Repository lookups and the contributor list that seeds `team.json`. |
| Contents | Read and write | Cloning into agent containers, pushing agent branches, merging approved pull requests, and the team-setup branch. |
| Issues | Read and write | Polling issues and comments, the agents' comments (also on pull requests), creating, assigning and labelling issues, and run transcripts. |
| Pull requests | Read and write | Polling pull requests and review comments, opening and updating agent pull requests, and the simulated advisor's reviews and merges. |
| Discussions | Read and write | The pinned "Team Roster and Discussion" thread: reading it and posting to it. |
| Workflows | Read and write | Installing `.github/workflows/render_team.yaml`, and agent pushes or merges that touch workflow files. Without it, team setup fails to push. |

The manifest `sciencehands github-app create` sends is this file,
`sciencehands/app/github_app_manifest.json`:

```json
--8<-- "sciencehands/app/github_app_manifest.json"
```

### Deliberately left out

- **Administration.** Writing a ruleset bypass for the [Team Renderer](#the-team-renderer-app),
  and deleting issues in `sciencehands reset-repo`, need repository admin. ScienceHands does
  those with an admin token you hold, never the App:
  `SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN`, or your own `gh` login. See
  [ruleset bypass automation](#ruleset-bypass-automation).
- **Actions.** `reset-repo` cancels and deletes workflow runs with the same admin
  credentials.

Keep the default branch protected, for example with a ruleset that requires pull requests.
*Contents: write* alone would let the agents push straight to it; protection is what makes
agent work land through reviewed pull requests.

## Check an App's permissions

To see how an App compares with this list (one you registered, or an older App that
predates it), run:

```bash
sciencehands github-app check                    # the App in your settings
sciencehands github-app check --repo OWNER/REPO  # also what that installation accepted
```

It only reads: it signs in as the App and asks GitHub for the App's registered
permissions and, with `--repo`, the installation's. It reports:

- `MISSING` or `TOO LOW`: ScienceHands needs this and some operation will fail. Exit
  status 1.
- `REMOVE` or `LOWER TO`: more than ScienceHands needs. Exit status 0.
- Webhook events the App subscribes to. ScienceHands uses none.
- For an installation, any needed permission it has not accepted yet.

It ends with a link to the App's **Permissions & events** page, the only place an App's
permissions can be changed (GitHub has no API for it).

### Trim an App that has too much

On that page, set each `REMOVE` permission to **No access**, lower each `LOWER TO` one,
clear any webhook events, and click **Save changes**. Then run
`sciencehands github-app check --repo OWNER/REPO` again for each repository it is
installed on, to confirm the App and its installations hold only the six permissions.
(Added permissions wait for an owner to accept them on each
installation.)

## Install it on your repositories

An App does nothing until it is installed. Open the link the command printed, or the App's
page → **Install App**, pick the owner, and choose **Only select repositories** with the
repositories ScienceHands should work on. You can add more later from the same page.

When you later add a permission to the App, each installation must **accept** it (the
owner gets a request on the installation's settings page). Until then the installation keeps
the old permissions, and calls that need the new one fail with "Resource not accessible by
integration".

## Connect it to ScienceHands

The create command already wrote these to `~/.config/sciencehands/.env`. If you registered
the App by hand, run `sciencehands init`, which asks for them:

| Setting | Value |
|---|---|
| `SCIENCEHANDS_GH_APP_CLIENT_ID` | The App's **Client ID** (General → About). |
| `SCIENCEHANDS_GH_APP_PRIVATE_KEY_PATH` | Path to the `.pem`, outside the repository, mode 600. |
| `SCIENCEHANDS_APP_SLUG` | The App's slug, the last part of its URL (`.../apps/<slug>`). **Required**: installation tokens cannot ask GitHub who they are, so without it the daemon cannot recognize its own comments and answers them. |
| `SCIENCEHANDS_GH_APP_INSTALLATION_ID` | Optional. Found from the repository when left unset. |

Then check that the App can see a repository:

```bash
sciencehands init --repo OWNER/REPO
```

Every setting, its value (secrets masked) and where it came from: `sciencehands config show`.
To verify a key without launching the daemon, run `python scripts/gh_app_token.py --repo OWNER/REPO`.
For how hourly token rotation reaches running containers, see
[Token rotation and Team Renderer internals](app-internals.md#token-rotation-and-team-renderer-internals).

## Register the App by hand

If the browser flow is not an option, for example on a machine without a browser:

1. Go to **Settings → Developer settings → GitHub Apps → New GitHub App**, on the
   organization (for an org-owned App) or on your account.
2. Give it a name and a homepage URL (any URL; the ScienceHands repository is fine).
3. Under **Webhook**, clear **Active**.
4. Under **Permissions → Repository permissions**, set the six permissions in
   [the table above](#what-the-app-needs). Leave everything else at *No access*.
5. Under **Where can this GitHub App be installed?**, choose **Only on this account**.
6. Click **Create GitHub App**, then **General → Private keys → Generate a private key**. The
   `.pem` downloads once; move it next to your settings file and `chmod 600` it.
7. [Install it](#install-it-on-your-repositories) and
   [connect it](#connect-it-to-sciencehands).


## The Team Renderer App

Team management's workflow commits generated roster files back to the default branch and
keeps the pinned team discussion up to date. It does both as a second, dedicated App, which
is allowed to bypass the branch's pull-request rule, so the agents' App stays gated. It needs
only **Contents: write**, **Discussions: write** and **Metadata: read**, and it is used only
inside GitHub Actions. Team management requires it.

### Creating the renderer App

Run this once when setting up team management (required when
`enable_team_management` is on):

```bash
sciencehands github-app create --renderer --repo OWNER/REPO
```

1. Opens the prefilled App page (Contents and Discussions read/write, no
   webhook). Click **Create GitHub App**. The key is saved next to your settings
   file (mode 600) and `SCIENCEHANDS_TEAM_RENDER_APP_ID` is recorded there.
2. Opens the install page. Install the App on the repos that use team management.
3. Stores `TEAM_RENDER_APP_ID` and `TEAM_RENDER_APP_PRIVATE_KEY` as Actions
   secrets (org-level for org repos, repo-level for personal repos).
4. Adds the App to the bypass list of every ruleset on those repos that requires
   pull requests.

Pass `--org ORG` instead of `--repo` to create it for an organization without
naming repos, and `--host` for GitHub Enterprise Server. Steps 3 and 4 require
admin on the org or repos; if they fail, set the secrets by hand:

```bash
gh secret set TEAM_RENDER_APP_ID --repo OWNER/REPO --body APP_ID
gh secret set TEAM_RENDER_APP_PRIVATE_KEY --repo OWNER/REPO < renderer.private-key.pem
```

(`--org ORG --visibility selected --repos NAME` instead of `--repo` for org
secrets.) Rulesets on private repos owned by a personal account require GitHub
Pro or a paid plan.

### Ruleset bypass automation

At daemon startup (and during `github-app create --renderer`), ScienceHands
conservatively appends the Team Renderer App to the `bypass_actors` of existing
branch rulesets that require pull requests. It never creates or removes rules
and never touches other bypass actors.

Writing a ruleset bypass requires **repo Admin**. Keep the agent-shared token
non-admin and set a dedicated admin token in
`SCIENCEHANDS_TEAM_RENDER_PROVISION_TOKEN` in your **host environment** (never
`secrets.env`).

If no admin token is available, add the renderer App to the bypass list **once,
by hand**:

1. Open the repo's **Settings → Rules → Rulesets** and click the ruleset that
   requires pull requests on the default branch.
2. Under **Bypass list**, click **Add bypass** and pick the renderer App
   (visible once installed on the repo).
3. Leave its mode as **Always allow** and click **Save changes**.

Classic branch-protection rules have no App bypass list on personal accounts;
use a ruleset instead. For **org-level rulesets**, add the App to the bypass in
the organization's ruleset settings once so every repo inherits it.

### Adding an existing renderer App

If your organization already has a Team Renderer App, configure and reuse it instead of
running `sciencehands github-app create --renderer` (which creates a new App). Get its App ID
from whoever manages it (it is on the App's **General** settings page). Steps 2 to 4 are
already done for repositories your organization has set up before.

1. Add its ID to the daemon's **host settings** file, usually
   `~/.config/sciencehands/.env`:

   ```env
   SCIENCEHANDS_TEAM_RENDER_APP_ID='<renderer App ID>'
   ```

   Do not put this in `secrets.env`. If you join your team's ScienceHands App with
   `sciencehands github-app join`, the shared settings may already include the renderer ID;
   otherwise add it yourself. Confirm the resolved value with `sciencehands config show`.

2. If the renderer App is not already installed on the required repositories, ask an organization owner to install the existing renderer App on each repository that uses team management. In the App's **Install App** settings, select those repositories.

3. Ensure the renderer credentials are available to each repository's
   `render_team.yaml` workflow as Actions secrets:
   - `TEAM_RENDER_APP_ID` with the renderer App ID
   - `TEAM_RENDER_APP_PRIVATE_KEY` with the App's private key PEM

   These can be organization secrets shared with the relevant repositories or repository
   secrets. For example, to set selected-repository organization secrets:

   ```bash
   gh secret set TEAM_RENDER_APP_ID --org YOUR_ORG --visibility selected --repos REPO --body <renderer App ID>
   gh secret set TEAM_RENDER_APP_PRIVATE_KEY --org YOUR_ORG --visibility selected --repos REPO < /path/to/renderer-private-key.pem
   ```

   Replace `REPO` with the repository name. If no one has the existing PEM, an authorized
   App manager must generate a new private key in the App's **General → Private keys** settings
   and update the secret. Never put this key in the daemon settings or `secrets.env`.

4. Ensure the App is in the PR-required ruleset's bypass list with **Always allow**. See
   [ruleset bypass automation](#ruleset-bypass-automation) for the manual steps.

The local `SCIENCEHANDS_TEAM_RENDER_APP_ID` setting is used by the daemon; the two Actions
secrets are used by the workflow. `sciencehands doctor --repo OWNER/REPO` does not verify
those workflow secrets.

## Help a teammate onto a new repository

When a teammate creates a repository for ScienceHands and asks you to set it up for your
team's Apps, check what is already in place before changing anything. Most of it often is.
Replace `YOUR_ORG` and `REPO` below.

1. **The repository.** It must have Discussions on:

    ```bash
    gh api repos/YOUR_ORG/REPO --jq '{visibility, has_discussions}'
    ```

2. **Both Apps are installed on it.** List the organization's installations (this needs an
   organization owner):

    ```bash
    gh api orgs/YOUR_ORG/installations \
      --jq '.installations[] | "\(.app_slug) app_id=\(.app_id) \(.repository_selection)"'
    ```

    An installation marked `all` already covers every repository, including new ones. One
    marked `selected` covers only the repositories picked on its settings page, so add the
    new one there ([Install it on your repositories](#install-it-on-your-repositories)).
    Check both the ScienceHands App and the Team Renderer App.

3. **The renderer's secrets reach it.** If `TEAM_RENDER_APP_ID` and
   `TEAM_RENDER_APP_PRIVATE_KEY` are organization secrets, check their visibility:

    ```bash
    gh api orgs/YOUR_ORG/actions/secrets --jq '.secrets[] | "\(.name) \(.visibility)"'
    ```

    `all` covers the repository. For `selected`, add the repository to each secret without
    handling the key itself:

    ```bash
    REPO_ID=$(gh api repos/YOUR_ORG/REPO --jq .id)
    gh api -X PUT orgs/YOUR_ORG/actions/secrets/TEAM_RENDER_APP_ID/repositories/$REPO_ID
    gh api -X PUT orgs/YOUR_ORG/actions/secrets/TEAM_RENDER_APP_PRIVATE_KEY/repositories/$REPO_ID
    ```

    If neither is an organization secret, set them as repository secrets
    ([Adding an existing renderer App](#adding-an-existing-renderer-app), step 3).

4. **A pull-request ruleset with the renderer on its bypass list.** A new repository has
   none:

    ```bash
    gh api repos/YOUR_ORG/REPO/rulesets --jq '.[] | "\(.name) \(.enforcement)"'
    ```

    Someone with admin on the repository adds one; see
    [Ruleset bypass automation](#ruleset-bypass-automation).

5. **If the teammate has not joined the App yet,** send them its settings and a private key
   made for them ([Join your organization's App](#join-your-organizations-app)). They then run
   `sciencehands github-app check --repo YOUR_ORG/REPO`.

## GitHub Enterprise Server

Everything above works on Enterprise Server. The App must be registered on that instance;
an App from github.com cannot reach it.

```bash
sciencehands github-app create --host github.example.com --org YOUR_ORG
```

The command records the host in your settings file as `SCIENCEHANDS_GITHUB_HOST`, as it does for github.com. Enterprise
Server has no GitHub-hosted runners, so also set `SCIENCEHANDS_TEAM_RUNS_ON` to your runners'
label; `sciencehands init` asks for it when the host is not github.com. Agent containers
need an agent-server image built with Enterprise support.

## Troubleshooting

| Symptom | Cause |
|---|---|
| `join` says GitHub rejected the key | The key belongs to another App, or was deleted on the App's settings page. Ask for a new one. |
| `… has no GitHub App with Client ID …` (GitHub's own message: `404 Integration not found`) | The Client ID is from another App, often the same-named App on another GitHub instance (github.com versus your Enterprise Server). Use the Client ID from the App's settings page on the host you set. Check `sciencehands config show`: a value marked `[shell]` comes from your shell and overrides every settings file. |
| `… rejected the private key …` (GitHub's own message: `401 A JSON web token could not be decoded`) | The Client ID is right, but the key belongs to some other App. Use a key generated on this App's settings page. To match a key to the list on that page, compare its fingerprint: `openssl rsa -in KEY.pem -pubout -outform DER 2>/dev/null \| openssl dgst -sha256 -binary \| openssl base64` prints the value GitHub shows after `SHA256:`. |
| `init` says the App is not installed on the repository | Install it there ([above](#install-it-on-your-repositories)), or check you used the App from the right GitHub instance. |
| "Resource not accessible by integration" | The installation lacks a permission: add it to the App, then accept it on the installation. |
| The daemon answers its own comments | `SCIENCEHANDS_APP_SLUG` is unset or wrong. |
| The log says `SCIENCEHANDS_GH_APP_INSTALLATION_ID=… is not an installation of this App` | A pinned installation id from another App, often left in a different settings file. ScienceHands carries on with the App's installation on the repository; remove the stale setting (`sciencehands config show` says which file holds it). |
| `github-app create` reports an expired code | The reply took over an hour, or was used already. Run it again; delete the half-created App first if GitHub made one. |
| "A key already exists" | A key for that slug is already next to your settings file. Move it away if it belongs to an App you deleted. |
