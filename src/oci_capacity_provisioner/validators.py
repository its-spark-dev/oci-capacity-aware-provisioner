"""Static and online validation.

Static validation needs no network and no credentials: it answers "is this
config internally coherent and complete?". Online validation additionally
answers "do these resources exist, and will this launch be allowed?".

Both return lists of :class:`~oci_capacity_provisioner.models.CheckResult` so
that ``validate-config`` and ``doctor`` can share the same checks and render
them identically.
"""

from __future__ import annotations

import base64
import binascii
import struct
from pathlib import Path
from typing import TYPE_CHECKING, Final

from oci_capacity_provisioner.constants import (
    A1_FLEX_SHAPE,
    MIN_RETRY_INTERVAL_SECONDS,
)
from oci_capacity_provisioner.errors import ConfigError, PrecheckError, classify_exception
from oci_capacity_provisioner.models import (
    CheckResult,
    CheckStatus,
    ProvisionerConfig,
)

if TYPE_CHECKING:
    from oci_capacity_provisioner.oci_gateway import OciGateway

# OpenSSH public key types OCI accepts in instance metadata. Restricting the
# list keeps a stray private key or an unrelated file from being injected.
_SUPPORTED_KEY_TYPES: Final[frozenset[str]] = frozenset(
    {
        "ssh-rsa",
        "ssh-ed25519",
        "ecdsa-sha2-nistp256",
        "ecdsa-sha2-nistp384",
        "ecdsa-sha2-nistp521",
        "sk-ssh-ed25519@openssh.com",
        "sk-ecdsa-sha2-nistp256@openssh.com",
    }
)

_PRIVATE_KEY_MARKERS: Final[tuple[str, ...]] = (
    "-----BEGIN OPENSSH PRIVATE KEY-----",
    "-----BEGIN RSA PRIVATE KEY-----",
    "-----BEGIN PRIVATE KEY-----",
    "-----BEGIN EC PRIVATE KEY-----",
    "-----BEGIN DSA PRIVATE KEY-----",
)


class SshKeyError(ConfigError):
    """The configured SSH public key is missing or not a usable public key."""


def require_home_region(gateway: OciGateway) -> str:
    """Confirm the working region is eligible for Always Free compute and storage."""
    remedy = (
        "Confirm the tenancy's home region in the OCI Console and use that region in "
        "[oci].region. The API user needs permission to inspect tenancies."
    )
    try:
        home_region = gateway.get_home_region()
    except Exception as exc:
        error = classify_exception(exc)
        code = f" / {error.code}" if error.code else ""
        raise PrecheckError(
            f"Could not verify the tenancy's home region ({error.category}{code}).",
            remedy=remedy,
        ) from exc
    if not home_region:
        raise PrecheckError("OCI did not report a home region for the tenancy.", remedy=remedy)
    if home_region != gateway.region:
        raise PrecheckError(
            f"Region {gateway.region} is outside the tenancy's home region ({home_region}). "
            "Always Free compute and boot volumes require the home region.",
            remedy=remedy,
        )
    return home_region


def read_ssh_public_key(path: Path) -> str:
    """Read and validate an OpenSSH public key file.

    Returns the normalised single-line key. Raises :class:`SshKeyError` with a
    specific message for each failure mode, because "invalid SSH key" alone
    sends users hunting through the wrong file.
    """
    expanded = path.expanduser()
    if not expanded.exists():
        raise SshKeyError(
            f"SSH public key not found: {expanded}",
            remedy=(
                "Generate one with `ssh-keygen -t ed25519` and point "
                "instance.ssh_public_key_path at the resulting .pub file."
            ),
        )
    if expanded.is_dir():
        raise SshKeyError(f"SSH public key path is a directory: {expanded}")
    try:
        raw = expanded.read_text(encoding="utf-8")
    except OSError as exc:
        raise SshKeyError(f"Could not read SSH public key {expanded}: {exc}") from exc

    if any(marker in raw for marker in _PRIVATE_KEY_MARKERS):
        raise SshKeyError(
            f"{expanded} is a PRIVATE key, not a public key.",
            remedy=(
                "Point ssh_public_key_path at the matching .pub file "
                f"(likely {expanded}.pub). Never share or upload the private key."
            ),
        )

    return validate_ssh_public_key_text(raw, source=str(expanded))


def validate_ssh_public_key_text(raw: str, *, source: str = "<inline>") -> str:
    """Validate an OpenSSH public key string and return it normalised."""
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if not lines:
        raise SshKeyError(f"SSH public key file {source} is empty.")
    if len(lines) > 1:
        raise SshKeyError(
            f"SSH public key file {source} contains {len(lines)} keys.",
            remedy="Supply a file with exactly one public key.",
        )

    key_line = lines[0]
    parts = key_line.split()
    if len(parts) < 2:
        raise SshKeyError(
            f"SSH public key in {source} is malformed.",
            remedy="An OpenSSH public key looks like 'ssh-ed25519 AAAAC3Nz... comment'.",
        )

    key_type, blob = parts[0], parts[1]
    if key_type not in _SUPPORTED_KEY_TYPES:
        supported = ", ".join(sorted(_SUPPORTED_KEY_TYPES))
        raise SshKeyError(
            f"Unsupported SSH key type {key_type!r} in {source}.",
            remedy=f"Supported types: {supported}.",
        )

    try:
        decoded = base64.b64decode(blob, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise SshKeyError(
            f"SSH public key in {source} is not valid base64.",
            remedy="Re-copy the .pub file; it may have been wrapped or truncated.",
        ) from exc

    # The wire format begins with a length-prefixed copy of the key type. If it
    # disagrees with the text prefix, the file has been edited or corrupted.
    if len(decoded) < 4:
        raise SshKeyError(f"SSH public key in {source} is truncated.")
    (embedded_length,) = struct.unpack(">I", decoded[:4])
    if embedded_length <= 0 or len(decoded) < 4 + embedded_length:
        raise SshKeyError(f"SSH public key in {source} is truncated.")
    embedded_type = decoded[4 : 4 + embedded_length].decode("ascii", errors="replace")
    if embedded_type != key_type:
        raise SshKeyError(
            f"SSH public key in {source} is inconsistent: declared {key_type!r} but "
            f"encodes {embedded_type!r}.",
            remedy="Regenerate the key pair; the .pub file appears to be corrupted.",
        )

    return key_line


# ---------------------------------------------------------------------------
# Static checks
# ---------------------------------------------------------------------------


def _ok(name: str, detail: str) -> CheckResult:
    return CheckResult(name=name, status=CheckStatus.PASS, detail=detail)


def _warn(name: str, detail: str, remedy: str | None = None) -> CheckResult:
    return CheckResult(name=name, status=CheckStatus.WARN, detail=detail, remedy=remedy)


def _fail(name: str, detail: str, remedy: str | None = None) -> CheckResult:
    return CheckResult(name=name, status=CheckStatus.FAIL, detail=detail, remedy=remedy)


def validate_static(config: ProvisionerConfig) -> list[CheckResult]:
    """Run every check that needs neither network nor credentials."""
    results: list[CheckResult] = []

    results.append(
        _ok("config.source", str(config.source_path))
        if config.source_path
        else _warn(
            "config.source",
            "No config file was loaded; using defaults and environment variables only.",
            remedy="Run `oci-capacity-provisioner init` to create config.toml.",
        )
    )

    for label, value, remedy in (
        (
            "oci.region",
            config.oci.region,
            "Set [oci].region, or export OCI_REGION.",
        ),
        (
            "oci.compartment_id",
            config.oci.compartment_id,
            "Set [oci].compartment_id, or export OCI_COMPARTMENT_ID.",
        ),
        (
            "oci.subnet_id",
            config.oci.subnet_id,
            "Set [oci].subnet_id, or export OCI_SUBNET_ID.",
        ),
    ):
        results.append(_ok(label, "set") if value else _fail(label, "not set", remedy=remedy))

    results.append(_ok("oci.profile", config.oci.profile))

    # Shape allowlist. The Pydantic model already rejects anything else, so this
    # is a visible restatement rather than a second gate.
    results.append(
        _ok("instance.shape", f"{config.instance.shape} (only permitted shape)")
        if config.instance.shape == A1_FLEX_SHAPE
        else _fail(
            "instance.shape",
            f"{config.instance.shape} is not permitted.",
            remedy=f"Only {A1_FLEX_SHAPE} is supported. There is no fallback shape.",
        )
    )

    results.append(
        _ok(
            "instance.resources",
            f"{config.instance.ocpus} OCPU / {config.instance.memory_gb} GB / "
            f"{config.instance.boot_volume_gb} GB boot volume",
        )
    )

    # SSH key
    try:
        key_line = read_ssh_public_key(config.instance.ssh_public_key_file)
    except SshKeyError as exc:
        results.append(_fail("instance.ssh_public_key", exc.message, remedy=exc.remedy))
    else:
        key_type = key_line.split()[0]
        results.append(
            _ok(
                "instance.ssh_public_key",
                f"{key_type} key at {config.instance.ssh_public_key_file}",
            )
        )

    # Retry pacing
    if config.retry.interval_seconds < MIN_RETRY_INTERVAL_SECONDS:  # pragma: no cover
        results.append(
            _fail(
                "retry.interval_seconds",
                f"{config.retry.interval_seconds}s is below the "
                f"{MIN_RETRY_INTERVAL_SECONDS}s floor.",
                remedy="Raise interval_seconds; the floor is not configurable.",
            )
        )
    else:
        results.append(
            _ok(
                "retry.interval_seconds",
                f"{config.retry.interval_seconds}s (floor {MIN_RETRY_INTERVAL_SECONDS}s)",
            )
        )
    results.append(_ok("retry.max_runtime_hours", f"{config.retry.max_runtime_hours:g}h"))
    results.append(
        _ok("retry.availability_domains", ", ".join(config.retry.availability_domains))
        if config.retry.availability_domains
        else _ok("retry.availability_domains", "discover at runtime")
    )

    # Image
    if config.image.image_id:
        results.append(
            _warn(
                "image.image_id",
                "A specific image OCID is pinned.",
                remedy=(
                    "Image OCIDs are region-specific. Leave image_id empty to keep this "
                    "config portable across regions."
                ),
            )
        )
    else:
        results.append(
            _ok(
                "image.selection",
                f"resolve latest {config.image.operating_system} "
                f"{config.image.operating_system_version} ({config.image.architecture})",
            )
        )

    # Networking intent
    if not config.instance.assign_public_ip:
        results.append(
            _warn(
                "instance.assign_public_ip",
                "Public IP assignment is disabled.",
                remedy="You will need a bastion or VPN to reach the instance over SSH.",
            )
        )
    else:
        results.append(_ok("instance.assign_public_ip", "enabled"))

    # Notifications
    if config.notification.enabled and not config.webhook_url:
        results.append(
            _warn(
                "notification.webhook",
                "Notifications are enabled but OCI_CAPACITY_WEBHOOK_URL is not set.",
                remedy="Export OCI_CAPACITY_WEBHOOK_URL, or set enabled = false.",
            )
        )
    elif config.notification.enabled:
        results.append(_ok("notification.webhook", "configured via OCI_CAPACITY_WEBHOOK_URL"))
    else:
        results.append(_ok("notification.webhook", "disabled"))

    # Logging destination
    log_file = config.logging.json_log_file
    if log_file is None:
        results.append(_warn("logging.json_log_path", "No JSON audit trail will be written."))
    else:
        results.append(_ok("logging.json_log_path", str(log_file)))

    return results


def has_failures(results: list[CheckResult]) -> bool:
    return any(result.status is CheckStatus.FAIL for result in results)


def has_warnings(results: list[CheckResult]) -> bool:
    return any(result.status is CheckStatus.WARN for result in results)
