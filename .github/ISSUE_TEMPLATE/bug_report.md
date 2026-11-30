---
name: Bug report
about: Report a defect in ScienceHands
title: "[BUG] "
labels: bug
assignees: ''

---

<!-- Security vulnerabilities and exposed secrets: do not file an issue.
     Follow SECURITY.md instead. -->

## Describe the Bug

A clear and concise description of what the bug is.

## Steps to Reproduce

1. Command run (the full `sciencehands ...` invocation), or what was posted on
   the target repository (issue, comment, mention)
2. Which agent was involved, if any (Co-Advisor, Co-Solver, SWE agent, a team
   role)
3. What you did next
4. See error

## Expected Behavior

What you expected to happen.

## Actual Behavior

What actually happens instead. Include the traceback or log excerpt, with
credentials, private repository content and internal hostnames redacted.

## Environment

- OS: [e.g. macOS 15, Ubuntu 24.04]
- Python version: [e.g. 3.12]
- ScienceHands revision: [release tag or git SHA]
- Agent-server image: [the `SCIENCEHANDS_AGENT_SERVER_IMAGE` tag, or default]
- LLM model and provider: [e.g. `litellm_proxy/gpt-5-mini` through a LiteLLM proxy]
- GitHub host: [github.com / GitHub Enterprise Server version]

## `sciencehands doctor` Output

```
Paste the output here, with anything sensitive redacted.
```

## Additional Context

Anything else that would help: whether it is a regression from a known-good
revision, whether it happens every time, related issues.
