# Security Policy

## Supported Versions

ScienceHands has no tagged release yet. Until `v0.1.0` is tagged, only the
current `main` branch receives fixes.

| Version | Supported |
|---|---|
| `main` (unreleased) | ✅ Current development branch |
| 0.1.x | ⏳ Supported once tagged |
| < 0.1.0 | ❌ No releases exist before 0.1.0 |

## Reporting a Vulnerability

**Do not open a public issue for a suspected vulnerability or an exposed
secret.**

Use GitHub's [private vulnerability reporting][pvr] for this repository
(Security → Report a vulnerability). If that is unavailable to you, email
<pemami@nlr.gov> or <jwillard@nlr.gov> directly.

[pvr]: https://docs.github.com/en/code-security/security-advisories/guidance-on-reporting-and-writing-information-about-vulnerabilities/privately-reporting-a-security-vulnerability

Please include:

- the affected revision, component, and (for the agent-server image) the image tag;
- reproduction steps or a proof of concept;
- the expected impact; and
- any known mitigation.

### What to Expect

- **Acknowledgment** within five business days.
- Validation and remediation coordinated privately with you.
- Credit in the advisory if you would like it and it is legally possible.

Please give us a reasonable opportunity to address the issue before any public
disclosure.

## Scope

ScienceHands runs LLM agents that act on GitHub repositories as a GitHub App,
inside Docker containers, with access to LLM, MCP and (optionally) HPC
credentials. The following are in scope:

- Credential, token, or key exposure in the repository, the published
  agent-server image, CI logs, or the files ScienceHands writes (run
  archives, conversation stores, the prompt viewer)
- Content posted on a target repository (issues, pull requests, comments,
  Discussions) that makes an agent leak credentials, act on a repository it
  was not asked to work on, or exceed the GitHub App permissions documented in
  [the GitHub App guide](docs/sciencehands/github-app.md)
- Escapes from the agent-server container to the host
- GitHub App token handling, including tokens outliving their intended use
- CI workflow vulnerabilities, including those reachable from fork pull
  requests

The following are generally **out of scope**:

- Vulnerabilities in third-party dependencies, such as the OpenHands SDK or
  LiteLLM. Report those upstream, though we welcome a heads-up.
- Attacks that require access you already have, such as the operator's
  machine, their `secrets.env`, or their GitHub App private key
- Model behavior concerns such as hallucination, bias, or output quality,
  which are research issues rather than security vulnerabilities. Please open
  a normal issue for those.

## Sensitive Data

Never commit access tokens, GitHub App private keys (`*.pem`), `secrets.env`,
`litellm/config.yaml`, LLM gateway keys, HPC credentials, personal data, or
private filesystem paths. The same applies to anything copied into the
agent-server image.

**If a secret is committed or published, rotate it immediately.** Removing it
from the latest revision or image tag is not sufficient: the value remains
recoverable from Git history and from older image versions, and must be
treated as compromised from the moment it was pushed.
