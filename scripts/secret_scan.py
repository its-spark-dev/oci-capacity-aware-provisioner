#!/usr/bin/env python3
"""Scan the repository for credentials, real identifiers, and stray artefacts.

Run before publishing, and in CI on every push::

    python3 scripts/secret_scan.py     # or:  make scan

The hard part of a scanner like this is not finding secrets; it is not crying
wolf. Two rules keep it useful:

* **Match material, not markers.** A test that asserts "this file is a private
  key, refuse it" contains the string ``-----BEGIN OPENSSH PRIVATE KEY-----``
  and always will. What matters is whether actual base64 key material follows.
* **Placeholders are allowed, and must look like placeholders.** Every example
  identifier in this repository either contains a word like ``example`` or
  ``placeholder``, or has a long run of one repeated character in its body — the
  convention Oracle's own documentation uses. An OCID with neither is reported,
  because a real one is effectively random.

Uses only the standard library, so it runs anywhere ``python3`` does.
"""

from __future__ import annotations

import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

# Generated files list dependency names and hashes; scanning them is noise.
EXCLUDED_PATHSPECS = (
    ":(exclude)uv.lock",
    ":(exclude)poetry.lock",
    ":(exclude)requirements*.txt",
)

# This file necessarily contains every pattern it looks for.
SELF = "scripts/secret_scan.py"

# Documentation that has to quote the patterns it forbids: the contributing
# guide spells out "no Co-authored-by: <tool>", and the PR template repeats it.
# Exempting the file is honest; weakening the pattern would not be.
ATTRIBUTION_EXEMPT = frozenset(
    {
        "CONTRIBUTING.md",
        ".github/pull_request_template.md",
        "docs/release-process.md",
    }
)

# The fingerprint and key_file checks exist to catch a committed `~/.oci/config`.
# A Markdown file is never that — it is the README showing users what their own
# config should look like. Scanning documentation for them only produces false
# positives, which is how a scanner stops being read.
CONFIG_SHAPED_SUFFIXES = frozenset({".toml", ".ini", ".cfg", ".conf", ".env", ".yaml", ".yml", ""})

PLACEHOLDER_WORD_RE = re.compile(
    r"example|placeholder|fake|demo|replace|test|dummy|sample|redacted", re.IGNORECASE
)

# The body of a real OCID is effectively random base32: a long run of one
# repeated character is the universal convention for a fabricated one, used by
# Oracle's own documentation and by this repository's fixtures.
REPEATED_RUN_RE = re.compile(r"(?:([a-z0-9])\1{5,})")


def is_placeholder_ocid(value: str) -> bool:
    """True when an OCID is obviously fabricated rather than a real identifier."""
    return bool(PLACEHOLDER_WORD_RE.search(value) or REPEATED_RUN_RE.search(value))


# An OCID with a real body: type, realm, optional region, then a substantial
# identifier. Bare prefixes like "ocid1.subnet." (used in validation code) and
# already-masked values like "ocid1.subnet...xample" do not match.
OCID_RE = re.compile(
    r"ocid1\.(tenancy|user|compartment|subnet|vcn|image|instance|bootvolume|volume)"
    r"\.[a-z0-9]+(\.[a-z0-9-]*)?\.[a-zA-Z0-9_-]{12,}"
)

PRIVATE_KEY_BEGIN_RE = re.compile(r"-----BEGIN (?:RSA |DSA |EC |OPENSSH |PGP )?PRIVATE KEY-----")
# Real key material: a long run of base64 on its own line.
KEY_MATERIAL_RE = re.compile(r"^[A-Za-z0-9+/=]{60,}$")

FINGERPRINT_RE = re.compile(r"^\s*fingerprint\s*=\s*[0-9a-f]{2}(:[0-9a-f]{2}){15}", re.IGNORECASE)
KEY_FILE_RE = re.compile(r"^\s*key_file\s*=\s*\S")
WEBHOOK_RE = re.compile(r"OCI_CAPACITY_WEBHOOK_URL\s*=\s*[\"']?https?://(\S+)")
TOKEN_RE = re.compile(
    r"(auth_token|access_token|api_key|client_secret|bearer)\s*[=:]\s*[\"'][A-Za-z0-9._-]{16,}",
    re.IGNORECASE,
)
SSH_PRIVATE_PATH_RE = re.compile(r"^\s*ssh_private_key")

# Attribution left behind by code-generation tooling. Product features and this
# scanner's own patterns are not matches.
ATTRIBUTION_RE = re.compile(
    r"co-authored-by:\s*(claude|anthropic|ai\b|openai|chatgpt)"
    r"|generated (?:with|by) (?:claude|ai\b|anthropic|chatgpt|copilot)"
    r"|ai-generated"
    r"|written with claude"
    r"|assisted by (?:claude|ai\b)",
    re.IGNORECASE,
)

FORBIDDEN_TRACKED_PATHS = ("config.toml", ".env", "logs", ".oci", ".coverage")
FORBIDDEN_TRACKED_RE = re.compile(
    r"(^|/)(CLAUDE\.md|\.claude/|\.cursor/|\.aider|\.agent/|htmlcov/|dist/|build/|[^/]+\.egg-info/)"
)

GREEN, RED, YELLOW, BOLD, RESET = (
    "\033[0;32m",
    "\033[0;31m",
    "\033[0;33m",
    "\033[1m",
    "\033[0m",
)


@dataclass
class Finding:
    path: str
    line: int
    detail: str


@dataclass
class Check:
    name: str
    findings: list[Finding] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not self.findings


def git(*args: str) -> list[str]:
    result = subprocess.run(  # noqa: S603 - fixed argv
        ["git", *args], cwd=REPO, capture_output=True, text=True, check=False
    )
    return [line for line in result.stdout.splitlines() if line.strip()]


def scannable_files() -> list[Path]:
    """Tracked files plus untracked-but-not-ignored ones."""
    listed = git(
        "ls-files", "--cached", "--others", "--exclude-standard", "--", *EXCLUDED_PATHSPECS
    )
    paths = []
    for name in listed:
        path = REPO / name
        if not path.is_file() or name == SELF:
            continue
        paths.append(path)
    return paths


def read_lines(path: Path) -> list[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []


def relative(path: Path) -> str:
    return str(path.relative_to(REPO))


def scan_files() -> list[Check]:
    checks = {
        name: Check(name)
        for name in (
            "no private key material",
            "no OCI API key fingerprints",
            "no OCI key_file paths",
            "no populated webhook URLs",
            "no auth tokens",
            "no real OCIDs",
            "no code-generation attribution",
        )
    }

    for path in scannable_files():
        lines = read_lines(path)
        name = relative(path)
        config_shaped = path.suffix.lower() in CONFIG_SHAPED_SUFFIXES
        attribution_exempt = name in ATTRIBUTION_EXEMPT

        for index, line in enumerate(lines, start=1):
            # Private keys: a BEGIN marker only counts when real material follows.
            if PRIVATE_KEY_BEGIN_RE.search(line):
                window = lines[index : index + 6]
                if any(KEY_MATERIAL_RE.match(candidate.strip()) for candidate in window):
                    checks["no private key material"].findings.append(
                        Finding(name, index, "private key block with key material")
                    )

            if config_shaped and FINGERPRINT_RE.search(line):
                checks["no OCI API key fingerprints"].findings.append(
                    Finding(name, index, line.strip()[:80])
                )

            if config_shaped and (KEY_FILE_RE.search(line) or SSH_PRIVATE_PATH_RE.search(line)):
                checks["no OCI key_file paths"].findings.append(
                    Finding(name, index, line.strip()[:80])
                )

            webhook = WEBHOOK_RE.search(line)
            if webhook and not re.search(r"example|placeholder|invalid", webhook.group(1), re.I):
                checks["no populated webhook URLs"].findings.append(
                    Finding(name, index, "webhook URL with a real host")
                )

            if TOKEN_RE.search(line):
                checks["no auth tokens"].findings.append(Finding(name, index, line.strip()[:80]))

            for match in OCID_RE.finditer(line):
                if not is_placeholder_ocid(match.group(0)):
                    checks["no real OCIDs"].findings.append(Finding(name, index, match.group(0)))

            if not attribution_exempt and ATTRIBUTION_RE.search(line):
                checks["no code-generation attribution"].findings.append(
                    Finding(name, index, line.strip()[:80])
                )

    return list(checks.values())


def scan_tracked_paths() -> list[Check]:
    tracked = git("ls-files")
    forbidden = Check("no secret or generated files tracked")

    for name in FORBIDDEN_TRACKED_PATHS:
        if name in tracked or any(entry.startswith(f"{name}/") for entry in tracked):
            forbidden.findings.append(Finding(name, 0, "must not be tracked by git"))

    for entry in tracked:
        if FORBIDDEN_TRACKED_RE.search(entry):
            forbidden.findings.append(Finding(entry, 0, "tooling or build artefact"))

    return [forbidden]


def scan_commit_range(commit_range: str | None) -> list[Check]:
    """Check commit messages in a range for attribution trailers."""
    check = Check("no attribution in commit messages")
    if not commit_range:
        return [check]
    messages = git("log", "--format=%H%x1f%B%x1e", commit_range)
    for entry in "\n".join(messages).split("\x1e"):
        if "\x1f" not in entry:
            continue
        sha, body = entry.split("\x1f", 1)
        if ATTRIBUTION_RE.search(body):
            check.findings.append(Finding(sha.strip()[:12], 0, "attribution in commit message"))
    return [check]


def main() -> int:
    commit_range = sys.argv[1] if len(sys.argv) > 1 else None

    checks: list[Check] = []
    print(f"{BOLD}Scanning working tree{RESET}")
    checks.extend(scan_files())
    checks.extend(scan_tracked_paths())
    if commit_range:
        print(f"{BOLD}Scanning commit messages in {commit_range}{RESET}")
    checks.extend(scan_commit_range(commit_range))

    failed = 0
    for check in checks:
        if check.passed:
            print(f"{GREEN}ok  {RESET} {check.name}")
            continue
        failed += 1
        print(f"{RED}FAIL{RESET} {check.name}")
        for finding in check.findings[:20]:
            location = f"{finding.path}:{finding.line}" if finding.line else finding.path
            print(f"       {location}  {finding.detail}")
        if len(check.findings) > 20:
            print(f"       ... and {len(check.findings) - 20} more")

    print()
    if failed:
        print(f"{RED}{failed} check(s) failed.{RESET}")
        return 1
    print(f"{GREEN}All scans passed.{RESET}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
