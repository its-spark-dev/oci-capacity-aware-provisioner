# Contributing

Thanks for considering it. This document covers how to work on the project and
the few rules that are not negotiable.

## The one rule that matters most

**No test, script, or workflow in this repository may create a real OCI
resource.**

Every automated test runs against an in-process fake. Provisioning compute in
someone's tenancy — a contributor's, a reviewer's, a CI runner's — is not
acceptable behaviour for a test suite, and a tool whose entire purpose is
avoiding accidental spend cannot have a test suite that spends.

Two independent opt-ins protect this:

| Variable | Enables |
|---|---|
| `OCI_CAPACITY_RUN_INTEGRATION=1` | Read-only calls against a real tenancy |
| `OCI_CAPACITY_RUN_MUTATION=1` | Additionally, tests that create resources |

Both are required for the mutation suite, so enabling "integration tests" in a
shell profile or a CI job cannot accidentally provision anything. CI sets
neither, and asserts that neither is set.

Verifying a real launch is a manual, supervised procedure — see
[docs/demo.md](docs/demo.md).

## Getting set up

Requires Python 3.12 or newer.

```bash
git clone https://github.com/its-spark-dev/oci-capacity-aware-provisioner
cd oci-capacity-aware-provisioner
make install
```

Confirm it works, with no credentials and no network:

```bash
make check   # lint, types, unit tests, simulated e2e, build
make demo    # the full flow against a fake tenancy
```

## Commands

| Command | What it does |
|---|---|
| `make install` | Create `.venv` and install with dev extras |
| `make format` | Format and auto-fix |
| `make lint` | Check formatting and lint rules |
| `make typecheck` | mypy, strict |
| `make test` | Unit tests with coverage |
| `make e2e` | Simulated end-to-end suite through the installed CLI |
| `make build` | Build and validate wheel and sdist |
| `make check` | Everything CI runs |
| `make verify-install` | Install the built wheel into a throwaway venv |
| `make scan` | Secret and attribution scan |
| `make demo` | Simulated demo |
| `make clean` | Remove build artefacts and caches |

`make check` must pass before you open a pull request.

## Coding style

Enforced by `ruff` (formatting and lint) and `mypy` (strict). `make format`
fixes most of it. Beyond the tools:

**Comments explain *why*.** The code already says what it does. A comment earns
its place by explaining a decision that is not obvious from reading — a
constraint, a trade-off, a bug that motivated the shape of something. Compare:

```python
# Bad: restates the code
# Set the retry strategy to NoneRetryStrategy
self._launch_retry_strategy = oci.retry.NoneRetryStrategy()

# Good: explains what breaks without it
# LaunchInstance must NOT inherit the default strategy. A capacity shortage
# surfaces as HTTP 500 / InternalError, which the default checker treats as a
# retryable 5xx: leaving it on fires up to eight LaunchInstance calls inside
# what this tool reports as one attempt.
self._launch_retry_strategy = oci.retry.NoneRetryStrategy()
```

**Tests document behaviour.** Name them after the behaviour, not the function:
`test_quota_worded_like_capacity_is_still_fatal`, not `test_classify_5`. Where a
test encodes a non-obvious decision, a one-line docstring saying why is worth
more than the assertion.

**Every new failure mode gets a test.** Especially the fail-closed ones. Most of
the value in this codebase is in what it refuses to do.

**Errors carry a remedy.** `ProvisionerError` takes a `remedy=`. If a user can
hit an error, they should be told what to do about it.

**Redaction is centralised.** Anything new that reaches a log line, a webhook
payload, or the state file goes through `redaction.py`. Never format an
identifier into a message by hand.

## Architecture

Read [docs/architecture.md](docs/architecture.md) before making a structural
change. The short version:

- **Policy modules are pure.** `policies.py`, `retry_policy.py`, and `errors.py`
  have no I/O. Keep it that way — it is what makes them testable and readable.
- **The OCI SDK lives behind `OciGateway`.** Nothing above that boundary imports
  `oci`. If you need a new OCI call, add it to the protocol, the SDK
  implementation, and the fake.
- **`provisioner.py` is the only module that launches an instance.**

## Testing

```bash
make test                     # unit
make e2e                      # simulated end-to-end
pytest tests/unit/test_policies.py -v
pytest -k "duplicate" -v
```

Coverage is gated at 90% for everything except `oci_gateway.py`, which is thin
SDK translation exercised by the opt-in integration suite; mocking it would only
assert the SDK's shape back at itself.

Read-only integration tests, if you have a tenancy:

```bash
OCI_CAPACITY_RUN_INTEGRATION=1 make integration
```

## Commits

[Conventional Commits](https://www.conventionalcommits.org/):

```
feat: add availability domain rotation
fix: treat STOPPED instances as consuming the allowance
docs: explain the retry interval floor
test: cover the invalidated retry token path
chore: prepare v0.1.0 release
refactor: extract usage measurement from the provisioner
ci: pin actions to major versions
```

Keep commits focused: one logical change each, with a message that explains why
if the reason is not obvious from the diff.

### No tooling attribution

Do not add trailers or notes attributing authorship to a code-generation tool —
no `Co-authored-by: Claude`, no "generated by", none of it, in commit messages,
source comments, documentation, or release notes. `make scan` checks for this.

This is about tool noise, not about credit: genuine human co-authorship and
upstream attribution in vendored or adapted code must be preserved.

Commits are authored with your own git identity. Do not change
`user.name`/`user.email` to something else.

## Pull requests

1. Branch from `main`: `git switch -c feat/your-change`
2. Make the change, with tests
3. `make check`
4. `make scan`
5. Update `CHANGELOG.md` under `## [Unreleased]` if the change is user-visible
6. Open the PR and fill in the template

The template includes a safety checklist. Please answer it even when the change
looks unrelated — most regressions here arrive through code that did not look
safety-relevant.

### What will be declined

Some things are out of scope permanently, because accepting them would change
what this project is:

- Falling back to another shape, another architecture, or a paid shape
- Any flag, environment variable, or config key that raises or disables the
  Always Free ceilings
- A retry interval below 300 seconds, or concurrent launch requests
- Installing or configuring software inside the provisioned instance
- Anything that reduces the tool to "retry faster"

The reasoning is in [ADR 0002](docs/adr/0002-separate-sdk-and-capacity-retries.md)
and [ADR 0003](docs/adr/0003-non-bypassable-cost-guardrails.md). If you think one
of them is wrong, open an issue arguing that — that is a legitimate discussion.

## Dependencies

New runtime dependencies need a reason. The current set is deliberately small,
and everything is MIT/BSD/Apache-2.0 compatible — see
[docs/dependency-licenses.md](docs/dependency-licenses.md).

A dependency under a licence that conflicts with MIT will not be accepted. If you
add one, update that document.

## Reporting bugs

Use the [issue templates](https://github.com/its-spark-dev/oci-capacity-aware-provisioner/issues/new/choose).
Include `doctor` output — it masks identifiers already.

**Never paste credentials.** See [SECURITY.md](SECURITY.md), and report
vulnerabilities privately rather than in an issue.

## Code of conduct

By participating you agree to the [Code of Conduct](CODE_OF_CONDUCT.md).
