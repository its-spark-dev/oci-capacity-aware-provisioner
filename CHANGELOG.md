# Changelog

All notable changes to this project are documented here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and
this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Before 1.0.0, minor versions may change behaviour; where they do, it is called
out explicitly. **A change to any cost guardrail is always at least a minor
release and always gets its own entry naming the number.**

## [Unreleased]

Nothing yet.

## [0.1.2] - 2026-12-16

### Fixed

- Retry after a timed-out `LaunchInstance` or duplicate-check call once
  reconciliation confirms no instance was created, instead of stopping as fatal.
- Translate local OCI SDK key-file, passphrase, and config parse errors into
  `ConfigError` with a remedy instead of raising an unhandled traceback.
- Show the local run record in `status` even when `[image].image_id` is empty
  (the default auto-resolved configuration).
- Keep rotating the starting availability domain across rounds when the Compute
  Capacity Report marks every domain as unavailable.
- Measure storage usage across every availability domain in the region during
  `doctor` even when `[retry].availability_domains` is restricted.
- Rebuild the OCI gateway during interactive `init` if the user enters a
  different region than the profile default.
- Update the Linux `systemd` example in `docs/background-running.md` to create
  and safely reference the default state directory under `ReadWritePaths`.
- Skip dependent OCI resource lookups in `doctor` when `compartment_id` or
  `subnet_id` is unset (such as before `init`), and clarify VCN/subnet creation
  and demo checkout prerequisites in `README.md`.

## [0.1.1] - 2026-12-08

### Fixed

- Require the OCI tenancy's home region for launch and dry-run, including with
  `--skip-doctor`. Always Free compute and boot volumes are scoped to that region.
- Report incomplete compartment usage scans during launch, and scope the
  doctor's duplicate check to the same compartment as the actual launch.
- Clarify the Python, SSH key, and OCI IAM requirements for a first run.

### Documentation

- Add a repository preview banner to the top of the README.

## [0.1.0] - 2026-08-05

First public release.

### Added

#### Capacity-aware provisioning
- Availability-domain rotation: one `LaunchInstance` request at a time, moving
  to the next domain on a host-capacity shortage. The starting domain shifts
  between rounds so one persistently full domain does not absorb every round's
  first attempt.
- Bounded retry pacing with a hard 300-second floor (default 600) and one-sided
  jitter. Runs are bounded by `max_runtime_hours`, capped at 168.
- Immediate stop on the first `RUNNING` instance.
- Optional Compute Capacity Report integration, used only to reorder the
  availability domains within a round — never to skip a launch attempt. A missing
  permission produces one warning and no behaviour change.

#### Cost and safety guardrails
- Single-shape allowlist (`VM.Standard.A1.Flex`). No fallback to any other
  shape, architecture, or paid alternative at any level.
- Tenancy-wide Always Free ceilings measured against live OCI state before every
  run: 2 A1 OCPUs, 12 GB A1 memory, 200 GB combined boot and block storage, at
  most 2 A1 instances, boot volumes between 50 and 200 GB. The ceilings are
  totals for the whole tenancy, not per-instance sizes.
- Usage is totalled across every compartment the caller can enumerate and every
  availability domain in the region, and deduplicated by OCID.
- Fail-closed accounting: if current usage cannot be measured, no launch request
  is sent. Only `TERMINATED` resources are counted as released.
- No CLI flag, environment variable, or config key relaxes any ceiling.

#### Duplicate prevention and idempotency
- Server-side display-name query before *every* launch request, treating every
  non-`TERMINATED` lifecycle state as a duplicate.
- `opc-retry-token` on every request, derived deterministically from the request
  fingerprint, the target availability domain, and a persisted epoch. The epoch
  advances only on token expiry (20 hours) or an `InvalidatedRetryToken`
  response — never merely because an attempt failed.
- Reconciliation against the Compute API after a timeout or a rejected token,
  before any further request.
- Machine-wide OS file lock, with stale-lock diagnosis that compares the recorded
  PID *and* its command line. Locks are never removed automatically.

#### Error handling
- Classification on exception type, HTTP status, and OCI service error code
  together — never a message substring alone.
- Host-capacity shortages (`500 InternalError` with a capacity-worded message),
  throttling, and transient transport failures are retried.
- Authentication, permission, quota, billing, invalid-parameter, SSH key, and
  guardrail failures stop the run immediately, as does **anything unrecognised**.
- `LaunchInstance` opts out of the OCI SDK's default retry strategy, which
  treats `500 InternalError` as a retryable 5xx and would otherwise fire up to
  eight launch attempts inside a single reported attempt.

#### Commands
- `init` — interactive and non-interactive configuration, with compartment,
  subnet, and image discovery. Writes `config.toml` with `0600` permissions and
  validates it.
- `doctor` — environment diagnosis with `PASS`/`WARN`/`FAIL`/`SKIP` per check and
  a remedy on every failure. A single `FAIL` blocks `launch`.
- `validate-config` — static by default, `--online` verifies OCI resources.
- `launch --dry-run` — prints the exact request without sending it.
- `launch --once` — one round, then stop.
- `launch` — the full bounded retry loop.
- `status` — the instance's current state, as OCI reports it.
- `version`.

#### Operability
- JSON Lines audit trail with UTC ISO-8601 timestamps, per-attempt outcomes, OCI
  error codes, and masked request IDs.
- Central redaction for every log line, webhook payload, and state file. OCID
  masking is idempotent, so values survive multiple redaction layers intact.
- Graceful `SIGINT`/`SIGTERM` shutdown from an interruptible wait: the in-flight
  call finishes, state is saved, the lock is released, exit 130.
- Distinct exit codes for success, configuration errors, pre-flight failures,
  a fatal error, capacity exhaustion, a held lock, and interruption. Capacity
  exhaustion (5) and a fatal error (1) are deliberately different, so a
  supervisor can treat "try again later" and "something is wrong" differently.
- Optional generic JSON webhook on terminal events only. The URL is read from
  `OCI_CAPACITY_WEBHOOK_URL` and is deliberately not a config field.

#### Packaging and quality
- `src` layout, `pyproject.toml`, wheel and sdist, console script
  `oci-capacity-provisioner`.
- `OciGateway` protocol isolating the OCI SDK, with a scripted in-memory fake
  that makes the whole domain layer testable without a tenancy or a network.
- Test suite covering configuration precedence, guardrails, error classification,
  retry pacing, idempotency, locking, redaction, and a simulated end-to-end run
  through the installed CLI as a subprocess.
- Integration tests against a real tenancy behind an explicit opt-in; tests that
  would create resources behind a second, independent one.
- CI on Linux and macOS across Python 3.12 and 3.13: lint, strict type checking,
  tests with a 90% coverage gate, packaging validation, a clean-environment wheel
  install, and a secret and attribution scan.

### Safety hardening

A pre-publication audit and the first CI run found ten defects in this release candidate, all in
paths the suite did not yet cover. They are recorded here rather than folded
silently into the feature list, because each one explains why a guardrail has
the shape it does — and because two of them were fail-opens in the cost
guardrail, which is the promise this project is built around. Every one now has
a regression test.

- **Usage is measured tenancy-wide.** Free-tier usage is totalled across every
  compartment the caller can enumerate, not just the one named in `config.toml`.
  The allowance is tenancy-wide, so an A1 instance in another compartment
  consumes it; measuring one compartment reported zero usage and would have
  permitted a launch taking the tenancy to double the allowance. `doctor` reports
  `allowance.scope` and warns when the sweep cannot be proven complete.
- **Usage is measured across the whole region.** Restricting
  `[retry].availability_domains` no longer narrows the usage measurement. Boot
  volumes are listed per availability domain, so launching into a subset while
  measuring only that subset undercounted the 200 GB storage ceiling.
- **Unknown lifecycle states count as consuming.** Duplicate detection and usage
  accounting matched an allowlist of known states, so a state Oracle adds later
  would be treated as free — a same-named instance in it would not block a
  launch, and its OCPUs would not count. Only `TERMINATED` releases resources;
  everything else, including an absent or unrecognised state, counts.
- **Fatal errors exit 1, not 5.** Every unsuccessful run returned
  `CAPACITY_EXHAUSTED`, including authentication, permission, quota, and billing
  failures. The systemd unit in the docs sets `SuccessExitStatus=0 5 130`, so a
  permission failure would have been reported to the supervisor as success.
  Fatal outcomes now exit 1 and print the error category.
- **Idempotency-token rejection is bounded.** A repeated
  `409 InvalidatedRetryToken` retried the same availability domain with no
  attempt cap and no backoff, which could have sent an unbounded stream of
  `LaunchInstance` calls — the exact behaviour this project exists to prevent.
  Rotation is now capped per domain.
- **Pre-flight failures are always classified.** A throttle or transport error
  during image resolution or availability-domain discovery escaped as an
  unclassified `ServiceError`, surfacing as "Unexpected error" with no remedy.
  Every pre-flight step now fails closed with a category and guidance, and a
  failure to confirm image/shape compatibility blocks the launch rather than
  propagating raw.
- **Image errors no longer misattribute the cause.** A throttle while reading a
  pinned image was reported as a region mismatch, sending users to debug the
  wrong thing.
- **The internet-gateway check searches the VCN's compartment.**
  `ListInternetGateways` is compartment-scoped, so a VCN in a shared network
  compartment was reported as having no gateway at all. When none is visible,
  the result is now "cannot confirm" rather than a false "none exists".
- **`version` and the SSH command are plain text.** Rich's automatic highlighter
  coloured tokens by inserting ANSI *inside* them, so
  `$(oci-capacity-provisioner version)` did not equal the version — breaking the
  release workflow's own consistency check — and the ssh command users copy
  carried escape sequences. Highlighting is off and both now bypass Rich.
- **`token_expired` tolerates a naive timestamp.** A hand-edited or
  foreign-written `token_issued_at` raised `TypeError` from the aware/naive
  subtraction, outside the `ValueError` guard, crashing the run.

### Security
- Private key material is never read, copied, stored, or logged.
- Generated files are written with owner-only permissions.
- The webhook URL is environment-only.
- Run state contains identifiers and timings, never secrets.
- CI runs with no OCI credentials of any kind.

### Notes
- Not published to PyPI. Install from a git tag or a release wheel.
- This tool does not guarantee Oracle's Always Free policy. Check the
  [official documentation](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm)
  and your own tenancy limits before an unattended run.

[Unreleased]: https://github.com/its-spark-dev/oci-capacity-aware-provisioner/compare/v0.1.2...HEAD
[0.1.2]: https://github.com/its-spark-dev/oci-capacity-aware-provisioner/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/its-spark-dev/oci-capacity-aware-provisioner/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/its-spark-dev/oci-capacity-aware-provisioner/releases/tag/v0.1.0
