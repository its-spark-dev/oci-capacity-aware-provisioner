# Changelog

All notable changes to this project are documented here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and
this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Before 1.0.0, minor versions may change behaviour; where they do, it is called
out explicitly. **A change to any cost guardrail is always at least a minor
release and always gets its own entry naming the number.**

## [Unreleased]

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
  most 2 A1 instances, boot volumes between 50 and 200 GB.
- Fail-closed accounting: if current usage cannot be measured, no launch request
  is sent.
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
  capacity exhaustion, a held lock, and interruption.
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

[Unreleased]: https://github.com/its-spark-dev/oci-capacity-aware-provisioner/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/its-spark-dev/oci-capacity-aware-provisioner/releases/tag/v0.1.0
