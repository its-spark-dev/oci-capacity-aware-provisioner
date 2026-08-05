# ADR 0002 — Keep transport retries and capacity retries separate

**Status:** Accepted · 0.1.0

## Context

"Retry" means two completely different things here, on timescales three orders
of magnitude apart:

- **Transport retry** — the TCP connection dropped mid-request. Retry in
  milliseconds; the user should never know.
- **Capacity retry** — Oracle has no free Ampere host in this availability
  domain. Retry in *minutes*, after rotating domains, and only a bounded number
  of times.

The OCI SDK ships a retry strategy that handles the first. It is enabled by
passing `retry_strategy=` to a client or an operation, and
`oci.retry.DEFAULT_RETRY_STRATEGY` retries HTTP 429 and 5xx with exponential
backoff and jitter, up to 8 attempts over roughly 600 seconds.

## The trap

Oracle's "Known Issues for Compute" documentation states that a launch blocked
by a temporary shortage "fails with the error code `InternalError` and a message
similar to `Out of host capacity`". The accompanying HTTP status is not
documented anywhere official; real transcripts consistently show 500.

`500 InternalError` is, to the SDK's default checker, an ordinary retryable 5xx.
Verified empirically against `oci` 2.184.0:

```python
TimeoutConnectionAndServiceErrorRetryChecker().should_retry(
    exception=ServiceError(500, "InternalError", {}, "Out of host capacity.")
)  # True
```

So a `ComputeClient` built with the default strategy, told once to launch an
instance, will send **up to eight `LaunchInstance` calls over ten minutes** — all
to the same availability domain, all invisible to the caller, all reported as a
single attempt.

That is precisely the request pattern this project exists to avoid. It also
defeats the availability-domain rotation, because all eight go to the same
domain, and it inflates the tenancy's request volume by 8× against the one API
most likely to throttle.

## Decision

Two layers, explicitly separated:

**Transport layer — the SDK's job.** Read operations (`list_instances`,
`get_subnet`, `list_images`, …) keep `DEFAULT_RETRY_STRATEGY`. A dropped
connection while listing instances should retry immediately and invisibly.

**Application layer — this tool's job.** `LaunchInstance` is called with
`retry_strategy=oci.retry.NoneRetryStrategy()`. Exactly one HTTP request per
attempt. The result comes back to `provisioner.py`, which classifies it and
decides what happens next:

| Category | Response |
|---|---|
| `CAPACITY` | Move to the next availability domain. When the round ends, wait ≥300 s with jitter |
| `THROTTLE` / transient 5xx | Short exponential backoff, capped at 60 s, at most 4 attempts |
| `TIMEOUT` | Query OCI for the instance before deciding anything |
| Anything else | Stop |

The short backoff is capped well below the capacity interval so the two layers
cannot compound into an unpredictable wait.

## Consequences

**Good**

- One launch attempt means one HTTP request. What the logs say is what happened.
- The availability-domain rotation works: attempt *n+1* goes to a different
  domain, which is where the capacity actually might be.
- Request volume against `LaunchInstance` is 8× lower than the default would
  produce.
- The two layers are independently testable — the application layer with a fake
  gateway, the transport layer by trusting the SDK, which is its job.

**Costs**

- A genuine transient 5xx on `LaunchInstance` — a real service blip, not a
  capacity shortage — is no longer retried by the SDK. The application layer
  handles it, but with its own bounded budget rather than the SDK's.
- The `NoneRetryStrategy` on that one call is easy to remove by accident. It
  carries a comment explaining what breaks, and `test_throttling_retries_are_bounded`
  fails if the counts change.

**Rejected alternatives**

- *Build a custom SDK retry checker that excludes `InternalError`.* Puts the
  capacity decision inside the SDK, where it cannot see availability domains,
  the deadline, or duplicate state — all of which the decision depends on.
- *Disable the SDK strategy everywhere.* Read calls would then fail a whole run
  over one dropped packet, for no benefit.
- *Leave the default and just count attempts differently.* The eight requests
  would still be sent, all to the same domain. The problem is the requests, not
  the accounting.
