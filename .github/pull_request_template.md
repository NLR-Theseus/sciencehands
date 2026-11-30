## Description

Summarize the change and the motivation behind it. Describe the user-visible
behavior, not just the implementation.

Fixes # (issue number)

## Type of Change

- [ ] Bug fix (non-breaking change which fixes an issue)
- [ ] New feature (non-breaking change which adds functionality)
- [ ] Breaking change (fix or feature that changes existing behavior)
- [ ] Documentation update
- [ ] Infrastructure, CI, Docker image, or tooling

## Compatibility

People run ScienceHands as a long-lived daemon against their own repositories.
Does this pull request change any of the following? See *Compatibility* in
[CONTRIBUTING.md](https://github.com/NLR-Theseus/sciencehands/blob/main/CONTRIBUTING.md).

- [ ] the `sciencehands` command, subcommands or flags
- [ ] `SCIENCEHANDS_*` environment variables or `secrets.env` keys
- [ ] the GitHub App permissions deployers must grant
- [ ] the team overlay format
- [ ] files ScienceHands writes into target repositories
- [ ] the agent-server image
- [ ] None of the above

If any box above is checked, describe how an existing deployment migrates.

## How Has This Been Tested?

List what you ran, and what you intentionally skipped and why.

```
# e.g.
pytest -q tests
```

- Integration tests or live runs, if any (GitHub host, LLM model, image tag):
- Tests skipped, and why:

## New Dependencies

Any new dependency, with its license. Write "None" if there are none.

## Checklist

- [ ] I have performed a self-review of my own changes
- [ ] I have made corresponding changes to the documentation
- [ ] I have added tests that cover this change, or explained why none are needed
- [ ] New and existing tests pass locally
- [ ] `uv.lock` (and `docker/requirements.txt`, if the image is affected) are updated for any dependency change
- [ ] No secrets, credentials, private repository content, internal hostnames
      or home-directory paths are included (see [SECURITY.md](https://github.com/NLR-Theseus/sciencehands/blob/main/SECURITY.md))

## AI/LLM Assistance

See *Guidelines for AI/LLM-Assisted Contributions* in
[CONTRIBUTING.md](https://github.com/NLR-Theseus/sciencehands/blob/main/CONTRIBUTING.md). Every pull request needs a human
reviewer who is accountable for the review.

- [ ] AI/LLM tools were primarily used to generate code or content in this pull request
- [ ] I have reviewed all such output line by line and understand it

## Additional Context

Anything else a reviewer should know.
