# ADR 0001 — Use the OCI Python SDK, not a shell retry loop

**Status:** Accepted · 0.1.0

## Context

The problem this project solves is widely "solved" already, by a one-liner:

```bash
while ! oci compute instance launch --shape VM.Standard.A1.Flex ...; do sleep 10; done
```

Variations circulate widely. Before writing anything, it is worth being explicit
about why that is not enough, because if it were, this repository should not
exist.

## Decision

Build a Python application on the official `oci` SDK, with a typed gateway
boundary, rather than shell-scripting the `oci` CLI.

## Rationale

### A shell loop cannot tell errors apart

`oci compute instance launch` exits non-zero for a capacity shortage, a
permission error, an exhausted quota, and a malformed subnet OCID alike. A loop
on `!` retries all four identically — forever, on the three that will never
succeed.

Distinguishing them needs the HTTP status *and* the OCI service error code, as
structured values. From the SDK that is `exc.status` and `exc.code`. From the
CLI it is text parsing against output Oracle does not treat as a contract.

### A shell loop cannot be idempotent

`opc-retry-token` is what makes a timed-out launch safe to repeat: OCI returns
the original instance instead of creating a second. The CLI does not expose it,
so a shell loop that times out and retries can create two instances with the
same display name — each consuming half of a 2-OCPU allowance. See
[ADR 0004](0004-idempotency-and-duplicate-prevention.md).

### A shell loop cannot enforce a cost ceiling

Refusing to overspend means listing every non-terminated A1 instance, listing
boot volumes per availability domain, listing block volumes, summing shape
configurations, adding the pending request, and comparing against a policy —
before sending anything. That is arithmetic over paginated JSON. It is possible
in `jq`. It is not reviewable in `jq`, and this is the code that decides whether
someone gets a bill.

### A shell loop cannot be tested

The safety-critical behaviour here is all about failure: what happens on a 429,
on a timeout after the server accepted the request, on an unrecognised error, on
`SIGINT` during a ten-minute sleep. Testing those means injecting failures,
which means a seam. In Python that is a `Protocol` and a fake. In shell it is
`PATH` manipulation and hope.

The suite that exists because of this decision is what caught the SDK's default
retry strategy silently retrying capacity errors ([ADR
0002](0002-separate-sdk-and-capacity-retries.md)).

### Python specifically

- The OCI Python SDK is first-party, current, and covers the Compute Capacity
  Report API.
- Type checking makes the gateway boundary enforceable rather than aspirational.
- `pipx` and `uv tool` give end users a single-command install that does not
  pollute their system Python.

## Consequences

**Good**

- Errors are classified on structured fields, and unknown ones fail closed.
- The guardrails are pure functions with direct test coverage.
- Idempotency tokens, waiters, and pagination come from the SDK rather than
  being reimplemented.
- Users install one command and get `doctor`, `--dry-run`, and `status` with it.

**Costs**

- A Python 3.12+ runtime is required. `pipx`/`uv` reduce this to one command,
  but it is more than "you already have bash".
- The `oci` SDK is a large dependency with a fast release cadence. Dependabot
  ignores its patch releases to keep the noise down.
- More code to maintain than a loop. The test suite is the mitigation.

**Rejected alternatives**

- *Shell wrapper around the OCI CLI* — cannot access retry tokens, cannot
  classify errors reliably, cannot be tested. This ADR exists to record that.
- *Terraform* — declarative, and this problem is imperative: "keep trying, in
  this order, until one works, then stop". Terraform's retry behaviour on
  `500 InternalError` is not controllable in the way this needs.
- *Go or Rust* — a single static binary would be a genuinely nicer install. The
  OCI SDKs for both are less complete around the Capacity Report API, and the
  cost of the Python runtime is largely absorbed by `pipx`.
