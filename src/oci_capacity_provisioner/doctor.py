"""Environment diagnosis.

``doctor`` exists so that the failure modes of a first run — a private subnet, an
x86 image, a missing IAM policy, an exhausted allowance — are discovered in five
seconds with an explanation, instead of forty minutes into a retry loop with an
``InvalidParameter``.

Every check returns a :class:`~oci_capacity_provisioner.models.CheckResult`.
A single ``FAIL`` blocks ``launch``; ``WARN`` never does.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass

from oci_capacity_provisioner.constants import A1_FLEX_SHAPE, default_state_dir
from oci_capacity_provisioner.errors import PrecheckError, classify_exception, describe_category
from oci_capacity_provisioner.image_resolver import is_windows, looks_aarch64, resolve_image
from oci_capacity_provisioner.locking import RunLock, lock_looks_stale
from oci_capacity_provisioner.models import (
    CheckResult,
    CheckStatus,
    ProvisionerConfig,
    ResolvedImage,
)
from oci_capacity_provisioner.oci_gateway import OciGateway
from oci_capacity_provisioner.policies import DEFAULT_POLICY, evaluate_guardrails
from oci_capacity_provisioner.redaction import mask_ocid
from oci_capacity_provisioner.state import StateStore, request_fingerprint
from oci_capacity_provisioner.usage import lookup_duplicates, measure_usage
from oci_capacity_provisioner.validators import require_home_region, validate_static

MINIMUM_PYTHON = (3, 12)


def _ok(name: str, detail: str) -> CheckResult:
    return CheckResult(name=name, status=CheckStatus.PASS, detail=detail)


def _warn(name: str, detail: str, remedy: str | None = None) -> CheckResult:
    return CheckResult(name=name, status=CheckStatus.WARN, detail=detail, remedy=remedy)


def _fail(name: str, detail: str, remedy: str | None = None) -> CheckResult:
    return CheckResult(name=name, status=CheckStatus.FAIL, detail=detail, remedy=remedy)


def _skip(name: str, detail: str) -> CheckResult:
    return CheckResult(name=name, status=CheckStatus.SKIP, detail=detail)


def _describe_failure(exc: Exception) -> tuple[str, str]:
    classified = classify_exception(exc)
    detail = f"{classified.category}"
    if classified.code:
        detail += f" / {classified.code}"
    if classified.status:
        detail += f" (HTTP {classified.status})"
    return detail, describe_category(classified.category)


@dataclass(slots=True)
class DoctorReport:
    """The full result set, plus the derived go/no-go decision."""

    results: list[CheckResult]
    resolved_image: ResolvedImage | None = None
    availability_domains: list[str] | None = None

    @property
    def failures(self) -> list[CheckResult]:
        return [r for r in self.results if r.status is CheckStatus.FAIL]

    @property
    def warnings(self) -> list[CheckResult]:
        return [r for r in self.results if r.status is CheckStatus.WARN]

    @property
    def ok(self) -> bool:
        return not self.failures

    def add(self, result: CheckResult) -> None:
        self.results.append(result)

    def extend(self, results: list[CheckResult]) -> None:
        self.results.extend(results)


def check_runtime() -> list[CheckResult]:
    """Interpreter and SDK availability. Runs before anything can fail usefully."""
    results: list[CheckResult] = []
    version = sys.version_info
    rendered = f"{version.major}.{version.minor}.{version.micro}"
    if (version.major, version.minor) >= MINIMUM_PYTHON:
        results.append(_ok("python.version", rendered))
    else:  # pragma: no cover - the package requires >=3.12 to install at all
        results.append(
            _fail(
                "python.version",
                f"{rendered} is older than the required {MINIMUM_PYTHON[0]}.{MINIMUM_PYTHON[1]}.",
                remedy=(
                    "Install with a Python 3.12+ interpreter, for example "
                    "`pipx install --python python3.12 .`"
                ),
            )
        )

    try:
        import oci  # noqa: PLC0415 - probing availability is the point

        results.append(_ok("oci.sdk", f"oci {oci.__version__}"))
    except ImportError:  # pragma: no cover - declared dependency
        results.append(
            _fail(
                "oci.sdk",
                "The Oracle OCI Python SDK is not importable.",
                remedy="Reinstall the tool so its dependencies are present.",
            )
        )
    return results


def check_identity(gateway: OciGateway, config: ProvisionerConfig) -> list[CheckResult]:
    """Authentication, region, and tenancy reachability."""
    results: list[CheckResult] = []
    try:
        tenancy_name = gateway.get_tenancy_name()
    except Exception as exc:  # noqa: BLE001 - reported as a check failure
        detail, remedy = _describe_failure(exc)
        results.append(
            _fail(
                "oci.authentication",
                f"Could not read the tenancy: {detail}",
                remedy=(
                    f"{remedy} Verify the API key is uploaded in the OCI Console under "
                    "Identity > Users > your user > API Keys, and that the fingerprint "
                    "in ~/.oci/config matches."
                ),
            )
        )
        return results

    results.append(_ok("oci.authentication", f"signed in to tenancy {tenancy_name!r}"))
    results.append(_ok("oci.region", gateway.region or "(unset)"))

    try:
        home_region = require_home_region(gateway)
    except PrecheckError as exc:
        results.append(_fail("oci.home_region", exc.message, exc.remedy))
    else:
        results.append(_ok("oci.home_region", f"{home_region} (also the working region)"))

    if not config.oci.compartment_id:
        results.append(_skip("oci.compartment", "[oci].compartment_id is not set"))
        return results

    try:
        compartments = gateway.list_compartments(gateway.tenancy_id)
    except Exception as exc:  # noqa: BLE001 - reported as a check failure
        detail, remedy = _describe_failure(exc)
        results.append(_warn("oci.compartments", f"Could not list compartments: {detail}", remedy))
    else:
        target = config.oci.compartment_id
        match = next((c for c in compartments if c.id == target), None)
        if match is not None:
            results.append(_ok("oci.compartment", f"{match.name} ({mask_ocid(match.id)})"))
        else:
            results.append(
                _warn(
                    "oci.compartment",
                    f"Compartment {mask_ocid(target)} was not in the accessible list "
                    f"({len(compartments)} visible).",
                    remedy=(
                        "It may still be usable if your policy grants direct access. "
                        "If launches fail with NotAuthorizedOrNotFound, this is why."
                    ),
                )
            )
    return results


def _resolve_availability_domains(
    gateway: OciGateway, config: ProvisionerConfig
) -> tuple[list[CheckResult], list[str], list[str]]:
    """Return ``(results, all region domains, target launch domains)``."""
    if not config.oci.compartment_id:
        return [_skip("oci.availability_domains", "[oci].compartment_id is not set")], [], []
    results: list[CheckResult] = []
    try:
        discovered = gateway.list_availability_domains(config.oci.compartment_id)
    except Exception as exc:  # noqa: BLE001 - reported as a check failure
        detail, remedy = _describe_failure(exc)
        results.append(
            _fail("oci.availability_domains", f"Could not list domains: {detail}", remedy)
        )
        return results, [], []

    names = [ad.name for ad in discovered]
    if not names:
        results.append(
            _fail(
                "oci.availability_domains",
                "The region reported no availability domains.",
                remedy="Check that [oci].region names a region your tenancy is subscribed to.",
            )
        )
        return results, [], []

    configured = config.retry.availability_domains
    if not configured:
        results.append(
            _ok("oci.availability_domains", f"{len(names)} discovered: {', '.join(names)}")
        )
        return results, names, names

    unknown = [name for name in configured if name not in names]
    if unknown:
        results.append(
            _fail(
                "oci.availability_domains",
                f"Configured domain(s) not present in {gateway.region}: {', '.join(unknown)}",
                remedy=(
                    f"Available here: {', '.join(names)}. "
                    "Leave the list empty to discover them automatically."
                ),
            )
        )
        return results, names, []

    results.append(
        _ok("oci.availability_domains", f"{len(configured)} configured: {', '.join(configured)}")
    )
    return results, names, list(configured)


def check_availability_domains(
    gateway: OciGateway, config: ProvisionerConfig
) -> tuple[list[CheckResult], list[str]]:
    """Resolve and validate the availability domains to rotate through."""
    results, _region_domains, target_domains = _resolve_availability_domains(gateway, config)
    return results, target_domains


def check_network(gateway: OciGateway, config: ProvisionerConfig) -> list[CheckResult]:
    """Subnet existence, VCN linkage, and public-IP reachability."""
    if not config.oci.subnet_id:
        return [_skip("network.subnet", "[oci].subnet_id is not set")]
    results: list[CheckResult] = []
    try:
        subnet = gateway.get_subnet(config.oci.subnet_id)
    except Exception as exc:  # noqa: BLE001 - reported as a check failure
        detail, remedy = _describe_failure(exc)
        results.append(
            _fail(
                "network.subnet",
                f"Could not read subnet {mask_ocid(config.oci.subnet_id)}: {detail}",
                remedy=(
                    f"{remedy} Subnet OCIDs are region-specific — confirm the subnet is in "
                    f"{gateway.region}."
                ),
            )
        )
        return results

    results.append(
        _ok("network.subnet", f"{subnet.display_name or '(unnamed)'} {subnet.cidr_block}")
    )
    if subnet.lifecycle_state != "AVAILABLE":
        results.append(
            _warn("network.subnet_state", f"Subnet lifecycle state is {subnet.lifecycle_state}.")
        )

    try:
        vcn = gateway.get_vcn(subnet.vcn_id)
    except Exception as exc:  # noqa: BLE001 - non-fatal diagnostic
        detail, _ = _describe_failure(exc)
        results.append(_warn("network.vcn", f"Could not read the parent VCN: {detail}"))
    else:
        results.append(
            _ok("network.vcn", f"{vcn.display_name or '(unnamed)'} ({vcn.lifecycle_state})")
        )

    if config.instance.assign_public_ip:
        if subnet.prohibit_public_ip_on_vnic:
            results.append(
                _fail(
                    "network.public_ip",
                    "The subnet is private: it prohibits public IPs on VNICs, but "
                    "assign_public_ip is true.",
                    remedy=(
                        "Choose a public subnet, or set instance.assign_public_ip = false "
                        "and reach the instance through a bastion."
                    ),
                )
            )
        else:
            results.append(_ok("network.public_ip", "subnet permits public IPs"))

        route = gateway.check_internet_route(subnet, config.oci.compartment_id)
        if route.reachable is True:
            results.append(_ok("network.internet_route", route.detail))
        elif route.reachable is False:
            results.append(
                _warn(
                    "network.internet_route",
                    route.detail,
                    remedy=(
                        "The launch will still succeed, but SSH from the internet will not "
                        "work until a 0.0.0.0/0 route to an internet gateway exists."
                    ),
                )
            )
        else:
            results.append(_warn("network.internet_route", route.detail))
    else:
        results.append(_skip("network.public_ip", "assign_public_ip is disabled"))

    return results


def check_shape(
    gateway: OciGateway, config: ProvisionerConfig, domains: list[str]
) -> list[CheckResult]:
    """Confirm the one permitted shape is actually offered here."""
    if not domains:
        return [_skip("compute.shape", "no availability domains resolved")]
    try:
        shapes = gateway.list_shapes(config.oci.compartment_id, availability_domain=domains[0])
    except Exception as exc:  # noqa: BLE001 - non-fatal diagnostic
        detail, _ = _describe_failure(exc)
        return [_warn("compute.shape", f"Could not list shapes: {detail}")]

    match = next((s for s in shapes if s.shape == A1_FLEX_SHAPE), None)
    if match is None:
        return [
            _fail(
                "compute.shape",
                f"{A1_FLEX_SHAPE} is not offered in {domains[0]} for this compartment.",
                remedy=(
                    "Ampere A1 is not available in every region. Check Oracle's region "
                    "availability, or pick a different region."
                ),
            )
        ]
    billing = f", billing_type={match.billing_type}" if match.billing_type else ""
    return [_ok("compute.shape", f"{A1_FLEX_SHAPE} available{billing}")]


def check_image(
    gateway: OciGateway, config: ProvisionerConfig
) -> tuple[list[CheckResult], ResolvedImage | None]:
    """Resolve (or verify) the boot image and sanity-check its architecture."""
    if not config.image.image_id and not config.oci.compartment_id:
        return [_skip("image.resolution", "[oci].compartment_id is not set")], None
    try:
        image = resolve_image(
            gateway,
            config.image,
            compartment_id=config.oci.compartment_id,
            shape=config.instance.shape,
        )
    except Exception as exc:  # noqa: BLE001 - reported as a check failure
        message = getattr(exc, "message", None) or str(exc)
        remedy = getattr(exc, "remedy", None)
        return [_fail("image.resolution", message, remedy)], None

    results = [_ok("image.resolution", f"{image.display_name} ({mask_ocid(image.id)})")]
    if is_windows(image):  # pragma: no cover - resolver already rejects these
        results.append(_fail("image.os", "Resolved image is a Windows image."))
    elif not looks_aarch64(image):
        results.append(
            _warn(
                "image.architecture",
                f"{image.display_name!r} does not advertise aarch64 in its name.",
                remedy=(
                    "The Compute API confirmed shape compatibility, so this is probably "
                    "fine, but double-check it is an Arm image."
                ),
            )
        )
    else:
        results.append(_ok("image.architecture", "aarch64"))
    return results, image


def check_allowance(
    gateway: OciGateway, config: ProvisionerConfig, domains: list[str]
) -> list[CheckResult]:
    """Measure current usage and project the requested instance against the policy."""
    if not config.oci.compartment_id:
        return [_skip("allowance.measurement", "[oci].compartment_id is not set")]
    if not domains:
        return [_skip("allowance.measurement", "no availability domains resolved")]
    snapshot = measure_usage(
        gateway, compartment_id=config.oci.compartment_id, availability_domains=domains
    )
    results: list[CheckResult] = []

    if not snapshot.measured:
        results.append(
            _fail(
                "allowance.measurement",
                f"Current usage could not be measured: {snapshot.usage.unmeasured_reason}.",
                remedy=(
                    "The provisioner refuses to launch when it cannot confirm the request "
                    "stays inside the free allowance. Grant read access to instances and "
                    "volumes in this compartment."
                ),
            )
        )
        return results

    usage = snapshot.usage
    if snapshot.complete:
        results.append(
            _ok(
                "allowance.scope",
                f"{len(snapshot.compartment_ids)} compartment(s) measured across the tenancy",
            )
        )
    else:
        results.append(
            _warn(
                "allowance.scope",
                f"The tenancy-wide sweep was incomplete: {snapshot.incomplete_reason}.",
                remedy=(
                    "The Always Free allowance is tenancy-wide, so the totals below may "
                    "undercount. Grant this user 'inspect compartments in tenancy' and "
                    "read access to instance-family and volume-family, or check the "
                    "unlisted compartments yourself before launching."
                ),
            )
        )
    results.append(
        _ok(
            "allowance.a1_ocpus",
            f"{usage.ocpus:g} in use across {usage.instance_count} A1 instance(s)",
        )
    )
    results.append(_ok("allowance.a1_memory_gb", f"{usage.memory_gb:g} GB in use"))
    results.append(
        _ok(
            "allowance.block_storage_gb",
            f"{usage.storage_gb:g} GB across {usage.volume_count} volume(s)",
        )
    )

    try:
        duplicates = lookup_duplicates(
            gateway,
            compartment_id=config.oci.compartment_id,
            display_name=config.instance.display_name,
        )
    except Exception as exc:  # noqa: BLE001 - an unavailable duplicate check blocks launch
        detail, remedy = _describe_failure(exc)
        results.append(
            _fail(
                "duplicate.instance", f"Could not check for an existing instance: {detail}", remedy
            )
        )
        return results
    if duplicates:
        existing = duplicates[0]
        results.append(
            _warn(
                "duplicate.instance",
                f"An instance named {existing.display_name!r} already exists "
                f"({existing.lifecycle_state}, {existing.availability_domain}).",
                remedy=(
                    "`launch` will treat this as a no-op and exit successfully rather "
                    "than create a second instance."
                ),
            )
        )
        # The allowance projection is meaningless here, and reporting it as a
        # failure would be actively wrong: the existing instance consumes the
        # allowance precisely *because* a previous run succeeded, and `launch`
        # is not going to create anything. Failing would leave a user unable to
        # run `doctor` cleanly after their instance is up.
        results.append(
            _skip(
                "allowance.projection",
                "not evaluated: an instance with this name already exists, so no "
                "launch request would be sent",
            )
        )
        return results

    results.append(
        _ok("duplicate.instance", f"no live instance named {config.instance.display_name!r}")
    )

    decision = evaluate_guardrails(
        requested_shape=config.instance.shape,
        requested_ocpus=config.instance.ocpus,
        requested_memory_gb=config.instance.memory_gb,
        requested_boot_volume_gb=config.instance.boot_volume_gb,
        usage=usage,
        policy=DEFAULT_POLICY,
    )
    if decision.allowed:
        results.append(_ok("allowance.projection", " | ".join(decision.summary_lines())))
    else:
        results.extend(
            _fail(
                "allowance.projection",
                violation,
                remedy=(
                    "Terminate unused A1 instances or volumes, or lower ocpus / "
                    "memory_gb / boot_volume_gb in config.toml."
                ),
            )
            for violation in decision.violations
        )
    return results


def check_local_runtime_state(config: ProvisionerConfig, image_id: str | None) -> list[CheckResult]:
    """Report on the machine-wide lock and any previous run's state."""
    results: list[CheckResult] = []
    lock = RunLock(display_name=config.instance.display_name)
    holder = lock.read_holder()
    if holder is None:
        results.append(_ok("runtime.lock", f"free ({lock.lock_path})"))
    elif holder.pid == os.getpid():
        # `launch` takes the lock before running the diagnosis, so seeing our
        # own lock is the expected case, not a conflict.
        results.append(_ok("runtime.lock", "held by this process"))
    else:
        stale, reason = lock_looks_stale(holder)
        if stale:
            results.append(
                _warn(
                    "runtime.lock",
                    f"A lock record from PID {holder.pid} remains. {reason}",
                    remedy=(
                        "Run `status` to check whether an instance already exists, then "
                        f"remove {lock.lock_path} if it is genuinely orphaned."
                    ),
                )
            )
        else:
            results.append(
                _fail(
                    "runtime.lock",
                    f"Held by PID {holder.pid} since {holder.started_at}. {reason}",
                    remedy="Wait for that run to finish, or stop it with SIGTERM.",
                )
            )

    if image_id:
        store = StateStore()
        fingerprint = request_fingerprint(config, image_id)
        state = store.load(fingerprint)
        if state.instance_id:
            results.append(
                _warn(
                    "runtime.state",
                    f"A previous run recorded instance {mask_ocid(state.instance_id)}.",
                    remedy="Run `status` to confirm whether it is still running.",
                )
            )
        elif state.attempts:
            results.append(
                _ok(
                    "runtime.state",
                    f"previous run: {state.attempts} attempt(s), last in "
                    f"{state.last_availability_domain or 'unknown AD'}",
                )
            )
        else:
            results.append(_ok("runtime.state", "no prior run recorded"))
    else:
        results.append(_skip("runtime.state", "image not resolved"))

    results.append(_ok("runtime.state_dir", str(default_state_dir())))
    return results


def run_doctor(config: ProvisionerConfig, gateway: OciGateway | None) -> DoctorReport:
    """Run the full diagnostic suite.

    With ``gateway=None`` only the offline checks run, which is what
    ``validate-config`` without ``--online`` does.
    """
    report = DoctorReport(results=[])
    report.extend(check_runtime())
    report.extend(validate_static(config))

    if gateway is None:
        report.add(_skip("oci.online", "online checks skipped (no --online)"))
        return report

    report.extend(check_identity(gateway, config))

    # Everything below needs a working credential; bail out early rather than
    # emit a cascade of identical authentication failures.
    if any(r.name == "oci.authentication" and r.status is CheckStatus.FAIL for r in report.results):
        report.add(_skip("oci.online", "remaining online checks skipped: authentication failed"))
        return report

    ad_results, region_domains, domains = _resolve_availability_domains(gateway, config)
    report.extend(ad_results)
    report.availability_domains = domains

    report.extend(check_network(gateway, config))
    report.extend(check_shape(gateway, config, domains))

    image_results, image = check_image(gateway, config)
    report.extend(image_results)
    report.resolved_image = image

    # Measure over EVERY domain in the region so restricting
    # availability_domains cannot undercount boot-volume storage.
    report.extend(check_allowance(gateway, config, region_domains))
    report.extend(check_local_runtime_state(config, image.id if image else None))
    return report
