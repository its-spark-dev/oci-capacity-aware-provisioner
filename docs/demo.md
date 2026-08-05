# Demo and manual verification

Two things live here: a simulated demo anyone can run in thirty seconds, and the
manual procedure for verifying a real launch against a real tenancy.

---

## The simulated demo

No Oracle Cloud account, no credentials, no network. Nothing is created
anywhere.

```bash
make install
make demo
```

The scenario: three availability domains, capacity available only in AD-3. The
script runs `doctor`, `launch --dry-run`, `launch --once`, `status`, and then
`launch --once` a second time to show duplicate prevention, and finally prints
the JSONL audit trail.

### What to look for

**`doctor` passes.** Every check reports against the simulated tenancy —
authentication, subnet, image resolution, shape availability, current usage, the
allowance projection.

**`--dry-run` sends nothing.** It prints the exact request, with identifiers
masked and the SSH key omitted, and the scenario's instance list stays empty.

**The rotation works.** With the capacity report enabled, AD-3 reports available
and is tried first. Turn the report off to see the full rotation:

```bash
OCI_CAPACITY_FAKE_SCENARIO=... oci-capacity-provisioner launch --once --no-capacity-report
```

**The second run creates nothing.** It finds the existing instance, reports it,
and exits 0 — with no `launch.attempt` added to the audit trail.

**Identifiers are masked everywhere.** In the console, in the log, and in the
state file: `ocid1.compartm...holder`, never the full value.

### Writing your own scenario

The demo's scenario file is a plain JSON document. Copy it and edit:

```json
{
  "region": "us-ashburn-1",
  "availability_domains": ["AD-1", "AD-2", "AD-3"],
  "subnet_prohibits_public_ip": false,
  "capacity_report_supported": true,
  "capacity_available_in": ["AD-3"],
  "attempts": [
    {"availability_domain": "AD-1", "result": "capacity"},
    {"availability_domain": "AD-2", "result": "error", "status": 429,
     "code": "TooManyRequests", "message": "slow down"},
    {"availability_domain": "AD-3", "result": "success"}
  ],
  "instances": [],
  "volumes": []
}
```

`result` is one of `capacity`, `success`, `error`, or `timeout`. Attempts are
consumed in order; an attempt with a pinned `availability_domain` only matches a
request for that domain. Running off the end of the list means "no capacity", so
you only need to script the interesting prefix.

Point the tool at it:

```bash
export OCI_CAPACITY_FAKE_SCENARIO=/path/to/scenario.json
oci-capacity-provisioner launch --once
```

Useful things to try:

| Change | What it demonstrates |
|---|---|
| `"subnet_prohibits_public_ip": true` | `doctor` fails before any request |
| `"attempts": []` | Capacity exhausted, exit 5 |
| `{"result": "error", "status": 403, "code": "NotAuthorized"}` | Fatal error, immediate stop |
| `{"result": "timeout"}` | Reconciliation against OCI |
| An `instances` entry with your `display_name` | Duplicate prevention |
| A `volumes` entry of 190 GB | The storage guardrail blocking a launch |

---

## Verifying a real launch

**This creates a real instance in a real tenancy.** It is deliberately a manual
procedure — no automated test does it. Verifying a launch means watching it,
checking the Console, and deciding when to terminate, which is a person's job.

### Before you start

- [ ] `doctor` passes with no `FAIL`
- [ ] The tenancy has no other Ampere A1 instances (or you have accounted for
      them in the allowance)
- [ ] You know whether the tenancy is Always Free or pay-as-you-go
- [ ] You have read the
      [Always Free documentation](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm)
- [ ] You have a budget alert configured in the Console

### 1. Read-only checks first

```bash
oci-capacity-provisioner doctor
oci-capacity-provisioner validate-config --online
oci-capacity-provisioner status
```

Optionally, the read-only integration suite:

```bash
OCI_CAPACITY_RUN_INTEGRATION=1 make integration
```

### 2. Dry run

```bash
oci-capacity-provisioner launch --dry-run
```

Read every line. Confirm the shape, OCPUs, memory, boot volume, subnet, and
availability domain order are what you intend, and that the allowance projection
is within the ceilings.

### 3. A single round

```bash
oci-capacity-provisioner launch --once
```

- Exit 0 with an instance: proceed to step 4.
- Exit 5: no capacity right now. Normal. Either repeat later or start a full run.
- Anything else: stop and investigate. Do not loop.

### 4. Verify what was created

```bash
oci-capacity-provisioner status
```

Then, in the OCI Console, confirm:

- Compute → Instances shows exactly **one** instance with your display name
- Its shape is `VM.Standard.A1.Flex` with the OCPUs and memory you asked for
- Its boot volume is the size you asked for
- Governance → Limits, Quotas and Usage shows A1 usage within the allowance
- Cost Analysis shows no unexpected charge

Then connect:

```bash
ssh ubuntu@<PUBLIC_IP>
```

### 5. Verify idempotency

```bash
oci-capacity-provisioner launch --once
```

Must exit 0, report the existing instance, and create nothing. Confirm in the
Console that there is still exactly one.

### 6. Clean up

The tool never terminates anything. Do it yourself, in the Console:

1. Compute → Instances → your instance → **Terminate**
2. Tick **Permanently delete the attached boot volume** — otherwise it survives
   and keeps consuming your 200 GB storage allowance
3. Confirm under Storage → Boot Volumes that nothing is left behind

### A full unattended run

```bash
caffeinate -is oci-capacity-provisioner launch            # macOS
systemctl --user start oci-a1-provisioner                 # Linux
```

See [background-running.md](background-running.md). Stop it with `Ctrl-C` or
`SIGTERM`, never `SIGKILL`.

---

## What "verified" means for a release

Before tagging, all of these must have been run and passed:

| Check | Command |
|---|---|
| Lint and formatting | `make lint` |
| Types | `make typecheck` |
| Unit tests and coverage | `make test` |
| Simulated end-to-end | `make e2e` |
| Build and metadata | `make build` |
| Clean-environment wheel install | `make verify-install` |
| Secret and attribution scan | `make scan` |
| The demo | `make demo` |

Everything above runs with no credentials and no network access to OCI.
