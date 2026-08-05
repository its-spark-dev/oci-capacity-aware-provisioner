# ADR 0004 — Prevent duplicates with a query, a token, and a lock

**Status:** Accepted · 0.1.0

## Context

OCI instance display names are **not unique**. Nothing in the API stops two
`LaunchInstance` calls from producing two instances called `oci-a1-instance`.

For this tool that is not a cosmetic problem. The Always Free Ampere allowance
is 2 OCPUs total. Two duplicate 2-OCPU instances do not just double the
resources — the second one is outside the free allowance entirely, and on a
pay-as-you-go tenancy it is billed.

Three distinct situations produce a duplicate:

1. **The request timed out client-side after the server accepted it.** The
   caller sees an error; OCI is building an instance. A naïve retry creates a
   second.
2. **Something else created it.** The tool runs for up to a week. A user gets
   impatient and clicks "Create instance" in the Console; a colleague runs the
   same config; a cron job fires a second copy.
3. **Two processes on the same machine.** Two terminal tabs, or a systemd unit
   plus a manual run.

## Decision

Three mechanisms, each covering a case the others cannot.

### 1. Query before every launch request

Before *each* `LaunchInstance` — not once at startup — the tool asks OCI whether
a non-terminated instance with this display name exists, using the server-side
`display_name` filter. If one does, the run ends as a successful no-op.

The "before each" is what covers case 2. A run lasting two days that checked
once at the start would be checking a fact that is 48 hours stale.

Non-terminated means every lifecycle state except `TERMINATED`, taken from
`oci.core.models.Instance.LIFECYCLE_STATE_*`: `MOVING`, `PROVISIONING`,
`RUNNING`, `STARTING`, `STOPPING`, `STOPPED`, `CREATING_IMAGE`, `TERMINATING`.
`STOPPED` counts — a stopped instance still holds its allocation, and creating a
second alongside it exceeds the allowance.

**If the query itself fails, no request is sent.** This was a real gap during
development: an unhandled exception in the duplicate check would have escaped
the classifier entirely. Proceeding without an answer is exactly how duplicates
get created, so a failed check is treated like any other error — retried if
transient, fatal otherwise — but never skipped.

### 2. An OCI retry token on every request

Every `LaunchInstance` carries `opc-retry-token`. OCI uses it to deduplicate:
a request repeated with the same token returns the original result instead of
performing the action again. That covers case 1, which the query cannot — during
the window between OCI accepting the request and the instance becoming visible,
a query returns nothing.

The token is derived deterministically:

```
token = "ocap-" + sha256(fingerprint | availability_domain | epoch)[:35]

fingerprint = sha256(region | compartment | subnet | display_name |
                     shape | ocpus | memory | boot_volume | public_ip | image)
```

Three inputs, three reasons:

- **The fingerprint** makes the token stable across processes and restarts. The
  same logical request always produces the same token, so a run resumed tomorrow
  presents the same one — no local state required for correctness.
- **The availability domain** is included because OCI invalidates a token
  presented with a materially different request body. One token reused across
  three domains earns `409 InvalidatedRetryToken`.
- **The epoch** is a persisted counter that advances *only* when the token must
  be abandoned: after 20 hours (inside Oracle's 24-hour token lifetime), or when
  OCI returns `InvalidatedRetryToken`. It deliberately does **not** advance
  because an attempt failed — that is what makes a timed-out launch safe to
  repeat verbatim.

`InvalidatedRetryToken` gets its own error category rather than being lumped in
with `InvalidParameter`, because it means something specific and actionable: an
earlier request *did* reach the service. The response is to reconcile against
OCI first, then mint a new token and retry once.

### 3. A machine-wide lock

An OS advisory file lock (via `filelock`) around every mutating command, covering
case 3. The kernel releases it if the process dies, which makes it crash-safe
without any liveness protocol.

A sidecar metadata file records the holder's PID, hostname, start time, and
**actual command line** so a blocked run can say something better than "resource
busy". Staleness is judged by comparing the recorded command line against what
that PID is running now — PID reuse is the failure mode, and a changed command
line is what reveals it. An earlier version pattern-matched for the package
name, which broke the moment the tool was invoked as `python -m` or under a test
runner.

The lock is **never removed automatically**. `doctor` reports what it found and
why; the user decides, after checking whether an instance already exists.

## Consequences

**Good**

- Every path that sends a launch request has passed a duplicate check that
  *succeeded*.
- A timed-out launch is safe to repeat: same token, same answer from OCI.
- Two processes on one machine cannot race.
- Re-running the tool after success is a no-op that exits 0, which makes it safe
  in a cron job or a systemd unit with `Restart=on-failure`.

**Costs**

- One extra `ListInstances` call per launch attempt. At one attempt per five
  minutes, that is negligible.
- Local state is not the source of truth and cannot be. A corrupt or missing
  state file is tolerated; the Compute API is asked instead.
- The lock is per-machine, not per-tenancy. Two machines running the same config
  can still race — but the pre-launch query catches that in almost every case,
  and the retry token catches the rest.

**Rejected alternatives**

- *Trust local state.* It cannot know about the Console, another machine, or a
  request that landed after a timeout.
- *A freeform tag or a defined tag as the identity key.* Requires tag namespace
  setup, is not filterable server-side, and adds an IAM permission. Display name
  is what users already think in.
- *A random token per attempt.* Would make the token useless — its whole purpose
  is being the same across a retry.
- *A distributed lock (an object in Object Storage, say).* Real complexity, a new
  failure mode, and another permission, to cover a case the query already
  handles.
