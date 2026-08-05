# Security Policy

## Do not put credentials in a public issue

Before pasting anything into an issue, a discussion, or a pull request, check it
for:

- the contents of `~/.oci/config`
- any `.pem` file or key material
- an API key fingerprint
- a webhook URL
- an auth token of any kind

OCIDs are identifiers rather than secrets, but they name your tenancy. Mask them
the way the tool does: `ocid1.subnet...xample`. `doctor`, `--dry-run`, and the
JSONL log already mask them for you — those outputs are safe to paste.

### If you have already posted a credential

Act first, tidy up after. Deleting the comment is **not** sufficient: GitHub
retains edit history, and the content may already be indexed or mirrored.

**An OCI API key:**

1. OCI Console → profile menu → **My profile** → **API keys**
2. Delete the exposed key **immediately**
3. Generate a new key pair, upload the new public key, update `~/.oci/config`
4. Review **Audit** in the Console for activity you do not recognise
5. Then edit or delete the comment

**A webhook URL:** rotate it at the receiving service, then unset
`OCI_CAPACITY_WEBHOOK_URL` and set the new one.

**An SSH private key:** generate a new pair, replace the public key on any
instance that trusts the old one, and treat every host that accepted it as
compromised.

## Reporting a vulnerability

**Do not open a public issue.**

Report privately through
[GitHub Security Advisories](https://github.com/its-spark-dev/oci-capacity-aware-provisioner/security/advisories/new).
That keeps the report and the discussion private until a fix is available.

Please include:

- what the vulnerability allows an attacker to do
- the affected version (`oci-capacity-provisioner version`)
- steps to reproduce, with credentials removed
- your assessment of the impact

### What to expect

| | |
|---|---|
| Acknowledgement | Within 7 days |
| Initial assessment | Within 14 days |
| Fix or a plan | Depends on severity; you will be kept informed |
| Disclosure | Coordinated — an advisory is published with the fix |

This is a small volunteer-maintained project. Response times are best effort,
and reports are taken seriously.

You will be credited in the advisory unless you prefer otherwise.

## Supported versions

| Version | Supported |
|---|---|
| 0.1.x | Yes |
| < 0.1.0 | No |

Before 1.0.0 only the latest minor version receives security fixes. Fixes are
released as a new patch version rather than backported.

## Scope

### In scope

- Credential exposure in logs, webhook payloads, state files, error messages, or
  generated configuration
- A failure of the redaction layer
- A way to bypass a cost guardrail without editing the source
- A way to create a duplicate instance despite the duplicate-prevention
  mechanisms
- Insecure file permissions on anything the tool writes
- A path or injection issue in configuration handling
- A dependency vulnerability that is reachable through this tool's code paths

### Out of scope

- Vulnerabilities in Oracle Cloud Infrastructure itself — report those to
  [Oracle](https://www.oracle.com/corporate/security-practices/assurance/vulnerability/reporting.html)
- Vulnerabilities in the `oci` SDK — report those to
  [oracle/oci-python-sdk](https://github.com/oracle/oci-python-sdk/security)
- Misconfiguration of your own tenancy, IAM policies, or security lists
- Unexpected Oracle Cloud charges. The guardrails are documented and enforced,
  but this tool does not and cannot guarantee Oracle's billing behaviour. See
  [Cost safety](README.md#cost-safety)
- The absence of a guardrail bypass. That is the design; see
  [ADR 0003](docs/adr/0003-non-bypassable-cost-guardrails.md)

## Security design

Worth knowing when assessing a report:

**Credentials are never handled by this tool.** Authentication is delegated
entirely to the OCI SDK, which reads `~/.oci/config`. The tool never reads,
copies, stores, or logs private key material. It reads only your *public* SSH key,
and refuses a private key with a specific error if you point it at one.

**All redaction is centralised** in
[`redaction.py`](src/oci_capacity_provisioner/redaction.py). Every log line,
webhook payload, and state file passes through it. Any leak is a bug in one file.

**Generated files are `0600`.** `config.toml`, run state, and lock metadata.

**The webhook URL is environment-only.** It is deliberately not a config field,
because webhook URLs commonly embed a secret and config files get pasted into bug
reports.

**Run state holds no secrets.** Identifiers, timings, and a derived idempotency
token — never key material, never the webhook URL, never a copy of your config.

**CI has no OCI credentials.** Every automated test runs against an in-process
fake. Tests against a real tenancy require an explicit opt-in; tests that would
create resources require a second, independent one.

**The repository is scanned** on every push by
[`scripts/secret_scan.py`](scripts/secret_scan.py), which looks for private key
material, API key fingerprints, populated webhook URLs, auth tokens, and OCIDs
that do not look like placeholders.
