"""Non-negotiable cost and capacity policy.

This module is the single place the Always Free ceilings are written down. The
values are constants, not settings: there is no CLI flag, environment variable,
or config key that raises them, and none should ever be added. See ADR 0003.

Oracle owns the actual Free Tier policy and can change it at any time. What this
module guarantees is narrower and honest: *this tool will not send a launch
request whose resulting tenancy-wide totals exceed the documented ceilings, and
it refuses to guess when it cannot measure current usage.*
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from oci_capacity_provisioner.constants import A1_FLEX_SHAPE
from oci_capacity_provisioner.models import InstanceInfo, VolumeUsage

# ---------------------------------------------------------------------------
# The policy itself
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FreeTierPolicy:
    """Ceilings this tool enforces before it will send a launch request.

    The numbers mirror Oracle's published "Always Free Resources" page for
    Ampere A1 and Block Volume as of the 0.1.0 release:

    * 2 OCPUs and 12 GB of memory total for ``VM.Standard.A1.Flex``, allocatable
      as one instance or split across at most two.
    * 200 GB of combined boot and block volume storage.
    * 50 GB minimum and 200 GB maximum for a boot volume.

    A widely-repeated "4 OCPUs / 24 GB" figure is out of date; Oracle's current
    wording is "equivalent to 2 OCPUs and 12 GB of memory". Enforcing the
    smaller number is both correct and the safer error to make.

    These are constants, not settings. Relaxing them is a source change and a
    release note, never a CLI flag or an environment variable. See ADR 0003.
    """

    shape: str = A1_FLEX_SHAPE

    max_total_ocpus: int = 2
    max_total_memory_gb: int = 12
    max_total_storage_gb: int = 200
    max_a1_instances: int = 2

    # 50 GB is the practical Compute minimum for a boot volume, and 200 GB is
    # the entire Always Free storage allowance.
    min_boot_volume_gb: int = 50
    max_boot_volume_gb: int = 200


DEFAULT_POLICY: Final = FreeTierPolicy()

# Only TERMINATED definitively frees an instance's allocation. Everything else —
# including a state Oracle adds after this release — is treated as consuming it.
#
# This is deliberately a denylist. An allowlist would silently treat an
# unrecognised lifecycle state as free, which is a fail-open in the two most
# safety-critical predicates in the project: "is this a duplicate?" and "does
# this count against the allowance?". Oracle has added instance states before
# (MOVING), and an unknown state is far more likely to be a live instance than a
# freed one.
TERMINAL_INSTANCE_STATES: Final[frozenset[str]] = frozenset({"TERMINATED"})
TERMINAL_VOLUME_STATES: Final[frozenset[str]] = frozenset({"TERMINATED"})

# Retained for documentation and for the doctor output: the states Oracle
# documents today. Not used as a gate — see the denylists above.
KNOWN_CONSUMING_INSTANCE_STATES: Final[frozenset[str]] = frozenset(
    {
        "MOVING",
        "PROVISIONING",
        "RUNNING",
        "STARTING",
        "STOPPING",
        "STOPPED",
        "CREATING_IMAGE",
        "TERMINATING",
    }
)


def is_live_instance(state: str | None) -> bool:
    """True when an instance in ``state`` blocks a same-named launch.

    An absent or unrecognised state counts as live. An instance we can see but
    cannot classify must not be assumed gone.
    """
    if not state:
        return True
    return str(state).upper() not in TERMINAL_INSTANCE_STATES


def is_consuming_instance(state: str | None) -> bool:
    """True when an instance in ``state`` still counts against the A1 allowance.

    ``STOPPED`` counts: a stopped instance keeps its OCPU and memory
    allocation. Only ``TERMINATED`` releases it.
    """
    if not state:
        return True
    return str(state).upper() not in TERMINAL_INSTANCE_STATES


def is_consuming_volume(state: str | None) -> bool:
    """True when a volume in ``state`` still counts against the storage allowance."""
    if not state:
        return True
    return str(state).upper() not in TERMINAL_VOLUME_STATES


# ---------------------------------------------------------------------------
# Usage accounting
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ResourceUsage:
    """Measured tenancy usage of the Always Free A1 and storage allowances."""

    ocpus: float
    memory_gb: float
    storage_gb: float
    instance_count: int
    volume_count: int
    measured: bool = True
    unmeasured_reason: str | None = None

    @classmethod
    def unmeasurable(cls, reason: str) -> ResourceUsage:
        """Return a usage record that will make every guardrail fail closed."""
        return cls(
            ocpus=0.0,
            memory_gb=0.0,
            storage_gb=0.0,
            instance_count=0,
            volume_count=0,
            measured=False,
            unmeasured_reason=reason,
        )


def summarise_usage(
    instances: list[InstanceInfo],
    volumes: list[VolumeUsage],
    *,
    policy: FreeTierPolicy = DEFAULT_POLICY,
) -> ResourceUsage:
    """Total the A1 compute and block storage a tenancy is currently using.

    Only instances of the allowlisted shape count towards the OCPU and memory
    allowance; volumes count in full regardless of what they are attached to,
    because the storage allowance is tenancy-wide.
    """
    a1_instances = [
        inst
        for inst in instances
        if inst.shape == policy.shape and is_consuming_instance(inst.lifecycle_state)
    ]
    live_volumes = [vol for vol in volumes if is_consuming_volume(vol.lifecycle_state)]
    return ResourceUsage(
        ocpus=sum(inst.ocpus for inst in a1_instances),
        memory_gb=sum(inst.memory_in_gbs for inst in a1_instances),
        storage_gb=sum(vol.size_in_gbs for vol in live_volumes),
        instance_count=len(a1_instances),
        volume_count=len(live_volumes),
    )


# ---------------------------------------------------------------------------
# Guardrail evaluation
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class GuardrailDecision:
    """The verdict on whether a specific launch may be sent to OCI."""

    allowed: bool
    violations: list[str]
    projected_ocpus: float
    projected_memory_gb: float
    projected_storage_gb: float
    policy: FreeTierPolicy

    def summary_lines(self) -> list[str]:
        """Render the projection as human-readable ``used -> projected/limit`` lines."""
        return [
            f"A1 OCPUs      : {self.projected_ocpus:g} / {self.policy.max_total_ocpus}",
            f"A1 memory (GB): {self.projected_memory_gb:g} / {self.policy.max_total_memory_gb}",
            f"Storage (GB)  : {self.projected_storage_gb:g} / {self.policy.max_total_storage_gb}",
        ]


def evaluate_guardrails(
    *,
    requested_shape: str,
    requested_ocpus: int,
    requested_memory_gb: int,
    requested_boot_volume_gb: int,
    usage: ResourceUsage,
    policy: FreeTierPolicy = DEFAULT_POLICY,
) -> GuardrailDecision:
    """Decide whether a launch request is within the Always Free ceilings.

    Fails closed on every uncertainty: an unmeasurable tenancy, a shape outside
    the allowlist, or a boot volume outside the supported range all produce
    ``allowed=False`` with an explanation rather than a best guess.
    """
    violations: list[str] = []

    if requested_shape != policy.shape:
        violations.append(
            f"Shape {requested_shape!r} is not permitted. This tool only provisions "
            f"{policy.shape} and never falls back to another shape."
        )

    if not usage.measured:
        violations.append(
            "Current tenancy resource usage could not be determined "
            f"({usage.unmeasured_reason or 'unknown reason'}). Refusing to launch: the "
            "provisioner cannot confirm the request stays inside the free allowance."
        )

    if requested_boot_volume_gb < policy.min_boot_volume_gb:
        violations.append(
            f"Boot volume {requested_boot_volume_gb} GB is below the OCI minimum of "
            f"{policy.min_boot_volume_gb} GB."
        )
    if requested_boot_volume_gb > policy.max_boot_volume_gb:
        violations.append(
            f"Boot volume {requested_boot_volume_gb} GB exceeds the Always Free storage "
            f"allowance of {policy.max_boot_volume_gb} GB."
        )

    projected_ocpus = usage.ocpus + requested_ocpus
    projected_memory = usage.memory_gb + requested_memory_gb
    projected_storage = usage.storage_gb + requested_boot_volume_gb

    if projected_ocpus > policy.max_total_ocpus:
        violations.append(
            f"Projected A1 OCPUs {projected_ocpus:g} would exceed the Always Free allowance "
            f"of {policy.max_total_ocpus} "
            f"(currently {usage.ocpus:g} in use across {usage.instance_count} instance(s)). "
            "There is no flag to raise this limit."
        )
    if projected_memory > policy.max_total_memory_gb:
        violations.append(
            f"Projected A1 memory {projected_memory:g} GB would exceed the Always Free "
            f"allowance of {policy.max_total_memory_gb} GB "
            f"(currently {usage.memory_gb:g} GB in use). There is no flag to raise this limit."
        )
    if projected_storage > policy.max_total_storage_gb:
        violations.append(
            f"Projected block storage {projected_storage:g} GB would exceed the Always Free "
            f"allowance of {policy.max_total_storage_gb} GB "
            f"(currently {usage.storage_gb:g} GB in use across {usage.volume_count} volume(s))."
        )
    if usage.measured and usage.instance_count >= policy.max_a1_instances:
        violations.append(
            f"The tenancy already has {usage.instance_count} Always Free A1 instance(s); "
            f"Oracle permits at most {policy.max_a1_instances}."
        )

    return GuardrailDecision(
        allowed=not violations,
        violations=violations,
        projected_ocpus=projected_ocpus,
        projected_memory_gb=projected_memory,
        projected_storage_gb=projected_storage,
        policy=policy,
    )
