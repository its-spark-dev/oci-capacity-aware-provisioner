# ADR 0003 — Cost guardrails have no bypass

**Status:** Accepted · 0.1.0

## Context

This tool runs unattended, for up to a week, against an API that creates
billable resources. Its users are disproportionately on new Oracle Cloud
accounts, where two things are true at once:

- Oracle's Always Free allowance for Ampere A1 is small and specific — **2 OCPUs
  and 12 GB of memory in total**, plus 200 GB of combined boot and block volume
  storage.
- A pay-as-you-go tenancy, or a free-tier account that has been upgraded, will
  create paid resources without complaint.

Meanwhile "4 OCPUs / 24 GB" circulates widely as the A1 allowance. Oracle's
current wording is *"this is equivalent to 2 OCPUs and 12 GB of memory"*. A tool
that trusted the folklore would let a user create an instance twice the size of
their allowance and only find out on the invoice.

Every configurable guardrail is eventually configured away. Someone hits the
limit at 2am, finds the flag in `--help`, and passes it.

## Decision

The ceilings are **constants in one module**, `policies.py`, on a frozen
dataclass. There is no CLI flag, no environment variable, and no config key that
raises or disables them.

```python
@dataclass(frozen=True, slots=True)
class FreeTierPolicy:
    shape: str = A1_FLEX_SHAPE
    max_total_ocpus: int = 2
    max_total_memory_gb: int = 12
    max_total_storage_gb: int = 200
    max_a1_instances: int = 2
    min_boot_volume_gb: int = 50
    max_boot_volume_gb: int = 200
```

Specifically **not** implemented, and not to be:

- `--allow-paid`
- `--allow-over-free-tier`
- `--skip-guardrails`
- `OCI_CAPACITY_ALLOW_PAID=1`
- a `[policy]` section in `config.toml`
- fallback to `VM.Standard.A2.Flex`, `A4`, AMD, Intel, or any other shape
- fallback to a smaller instance when the requested one will not fit

Raising a ceiling is a source change, a test change, and a release note.

### Enforcement

Before any launch request, `usage.py` lists every non-terminated A1 instance and
every live boot and block volume across all availability domains, and totals
them. `policies.evaluate_guardrails` adds the pending request and compares.

#### Measurement is tenancy-wide, because the allowance is

An early version measured only the compartment named in `config.toml`. That was
a fail-open, and a serious one: an A1 instance in *any* compartment consumes the
allowance, so a user pointing the tool at an empty compartment would see zero
usage and be allowed to launch a second 2-OCPU instance — taking the tenancy to
double the allowance, billable on a pay-as-you-go account.

Measurement therefore sweeps every compartment the caller can enumerate, and
deduplicates by OCID (a root-compartment listing and a child listing can return
the same resource). Two failure modes are treated differently on purpose:

- **The configured compartment cannot be measured** → unmeasurable, and every
  guardrail refuses. This is the compartment we were pointed at; not being able
  to read it means we know nothing.
- **Some other compartment cannot be measured** → the sweep is marked
  incomplete, `doctor` raises `allowance.scope: WARN` naming the reason, and the
  run proceeds on the totals that *were* obtained.

The second case is a deliberate, disclosed weakening. Failing closed there would
lock out every user on a restricted IAM policy — common in a corporate tenancy,
where a user is scoped to one compartment and has no way to see the rest. Such a
user cannot answer the tenancy-wide question with any tool, so refusing to run
would trade a real capability for a guarantee we could not deliver anyway. What
the tool owes them is honesty about what it measured, and that is what the
warning provides.

Two properties matter as much as the numbers:

**It fails closed.** If usage cannot be measured — a permission error, an empty
availability-domain list, a failed pagination — `ResourceUsage.unmeasurable()` is
returned and *every* guardrail rejects. Not knowing is never treated as zero.

**It counts stopped instances.** A `STOPPED` A1 instance still holds its OCPU and
memory allocation. Only `TERMINATED` frees them. The lifecycle states are taken
from `oci.core.models.Instance.LIFECYCLE_STATE_*` rather than guessed.

### Shape allowlist

`ALLOWED_SHAPES` has exactly one entry. It is checked twice — when the config is
parsed, and again inside `evaluate_guardrails` before the request goes out —
because a config-time check alone would not survive a programmatic caller.

No fallback shape exists at any level. Falling back to a paid shape when the free
one is unavailable is the single worst thing this tool could do: the user asked
for something free and would get a bill, having done nothing wrong.

## Consequences

**Good**

- A user who reads the README and runs the tool cannot be surprised by a bill
  from *this* tool's actions.
- The guardrails are pure functions with direct tests, including the fail-closed
  paths.
- "Can I turn this off?" has one answer for every guardrail, and it is in the
  README as a table.

**Costs**

- A user who legitimately wants a larger paid instance cannot use this tool. That
  is correct: they should use Terraform or the OCI Console, which are built for
  it. The README says so.
- If Oracle raises the Always Free allowance, this project needs a release to
  follow. Acceptable — that is a rare event, and the alternative is trusting a
  number the user typed.
- Users on a tenancy that legitimately has more capacity available will find the
  2-OCPU ceiling restrictive. The error message names the exact ceiling and says
  there is no flag, rather than being vague about it.

**What this does not claim**

The README states it plainly and so does this ADR: **this tool does not guarantee
Oracle's Free Tier policy.** It enforces the ceilings it was built with. Oracle
owns the policy and can change it without changing this tool. Users must check
[the official Always Free
documentation](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm)
and their own tenancy limits before running anything unattended.
