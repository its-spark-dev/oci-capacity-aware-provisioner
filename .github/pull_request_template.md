## What this changes

<!-- One or two sentences. What is different after this PR, and why? -->

## Why

<!-- The problem being solved. Link an issue if there is one. -->

## How it was verified

<!-- The commands you actually ran, and what they showed. -->

```
make check
```

---

## Checklist

- [ ] `make check` passes locally (lint, types, unit tests, simulated e2e, build)
- [ ] New behaviour is covered by tests, including at least one failure case
- [ ] `python3 scripts/secret_scan.py` passes
- [ ] No credentials, real OCIDs, API key fingerprints, or webhook URLs are in the diff
- [ ] No real OCI resources were created while developing this (or, if they were, they were created manually and terminated)
- [ ] Commit messages follow Conventional Commits and carry no tooling attribution
- [ ] `CHANGELOG.md` updated under `## [Unreleased]` if the change is user-visible

## Safety

Answer these even when the change looks unrelated — most regressions in this
project arrive through code that did not look safety-relevant.

- [ ] This does **not** add a fallback to any shape other than `VM.Standard.A1.Flex`
- [ ] This does **not** add any way — flag, environment variable, or config key — to raise or bypass the Always Free ceilings
- [ ] This does **not** lower the 300-second minimum retry interval or introduce concurrent launch requests
- [ ] Duplicate detection still runs before every launch request
- [ ] Unrecognised errors are still treated as fatal
- [ ] Anything new that reaches a log, a webhook, or the state file goes through `redaction.py`
