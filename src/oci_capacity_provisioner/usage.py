"""Measuring what a tenancy is already consuming.

The guardrails in :mod:`oci_capacity_provisioner.policies` are pure functions
over a :class:`~oci_capacity_provisioner.policies.ResourceUsage`. This module is
the impure half: it asks OCI what exists right now.

Two properties matter as much as the arithmetic:

**Scope.** The Always Free allowance is *tenancy-wide*, so measuring a single
compartment undercounts. An A1 instance in a compartment this tool was not
pointed at still consumes the allowance. Measurement therefore sweeps every
compartment the caller can see, and says so explicitly when that sweep cannot be
proven complete.

**Failing closed.** If the configured compartment cannot be measured — no
availability domains to enumerate boot volumes in, a permission error listing
instances — the returned usage is marked unmeasured and every guardrail refuses
the launch. Guessing here would mean guessing about someone's bill.

The sweep costs one ``ListCompartments``, one ``ListInstances`` and one
``ListVolumes`` per compartment, and one ``ListBootVolumes`` per compartment and
availability domain. It runs once per run (in pre-flight) and once per
``doctor`` — never per launch attempt.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from oci_capacity_provisioner.errors import classify_exception
from oci_capacity_provisioner.models import InstanceInfo, VolumeUsage
from oci_capacity_provisioner.oci_gateway import OciGateway
from oci_capacity_provisioner.policies import (
    DEFAULT_POLICY,
    FreeTierPolicy,
    ResourceUsage,
    is_live_instance,
    summarise_usage,
)
from oci_capacity_provisioner.redaction import mask_ocid


@dataclass(frozen=True, slots=True)
class UsageSnapshot:
    """Measured usage, the records it came from, and how complete the sweep was."""

    usage: ResourceUsage
    instances: list[InstanceInfo]
    volumes: list[VolumeUsage]
    compartment_ids: list[str] = field(default_factory=list)
    complete: bool = True
    incomplete_reason: str | None = None

    @property
    def measured(self) -> bool:
        return self.usage.measured


def _describe(exc: Exception) -> str:
    classified = classify_exception(exc)
    code = f" / {classified.code}" if classified.code else ""
    return f"{classified.category}{code}"


def resolve_measurement_scope(
    gateway: OciGateway, configured_compartment_id: str
) -> tuple[list[str], str | None]:
    """Return the compartments to measure, and why the list may be incomplete.

    The allowance is tenancy-wide, so this asks for every compartment the caller
    can see. When that enumeration is not permitted — common in a corporate
    tenancy where a user is scoped to one compartment — it falls back to the
    configured compartment and returns a reason, rather than pretending the
    narrower number is the tenancy total.
    """
    try:
        compartments = gateway.list_compartments(gateway.tenancy_id)
    except Exception as exc:  # noqa: BLE001 - degrades to a narrower, declared scope
        return [configured_compartment_id], (
            f"compartments could not be enumerated ({_describe(exc)}), so only the "
            "configured compartment was measured; A1 resources elsewhere in the "
            "tenancy are not counted"
        )

    ids = [item.id for item in compartments]
    if configured_compartment_id and configured_compartment_id not in ids:
        ids.append(configured_compartment_id)
    if not ids:
        return [configured_compartment_id], (
            "no compartments were returned, so only the configured compartment was measured"
        )
    return ids, None


def measure_usage(
    gateway: OciGateway,
    *,
    compartment_id: str,
    availability_domains: list[str],
    policy: FreeTierPolicy = DEFAULT_POLICY,
) -> UsageSnapshot:
    """Total the tenancy's live A1 compute and block storage.

    ``availability_domains`` must be the complete list for the region: boot
    volumes are listed per availability domain, so an incomplete list would
    undercount storage and let a launch through that should not be.

    Results are deduplicated by OCID, because a compartment listing and a
    tenancy-root listing can legitimately return the same resource.
    """
    if not availability_domains:
        return UsageSnapshot(
            usage=ResourceUsage.unmeasurable(
                "no availability domains were resolved, so boot volumes cannot be enumerated"
            ),
            instances=[],
            volumes=[],
        )

    compartment_ids, scope_reason = resolve_measurement_scope(gateway, compartment_id)
    partial: list[str] = []
    if scope_reason:
        partial.append(scope_reason)

    instances: dict[str, InstanceInfo] = {}
    for target in compartment_ids:
        try:
            for instance in gateway.list_instances(target):
                instances[instance.id] = instance
        except Exception as exc:  # noqa: BLE001 - fail closed or degrade, decided below
            if target == compartment_id:
                # The compartment we were actually pointed at must be measurable.
                return UsageSnapshot(
                    usage=ResourceUsage.unmeasurable(f"could not list instances: {_describe(exc)}"),
                    instances=[],
                    volumes=[],
                    compartment_ids=compartment_ids,
                    complete=False,
                )
            partial.append(f"instances in {mask_ocid(target)} ({_describe(exc)})")

    volumes: dict[str, VolumeUsage] = {}
    for target in compartment_ids:
        try:
            for volume in gateway.list_volumes(target, availability_domains):
                volumes[volume.id] = volume
        except Exception as exc:  # noqa: BLE001 - fail closed or degrade, decided below
            if target == compartment_id:
                return UsageSnapshot(
                    usage=ResourceUsage.unmeasurable(f"could not list volumes: {_describe(exc)}"),
                    instances=list(instances.values()),
                    volumes=[],
                    compartment_ids=compartment_ids,
                    complete=False,
                )
            partial.append(f"volumes in {mask_ocid(target)} ({_describe(exc)})")

    instance_list = list(instances.values())
    volume_list = list(volumes.values())
    return UsageSnapshot(
        usage=summarise_usage(instance_list, volume_list, policy=policy),
        instances=instance_list,
        volumes=volume_list,
        compartment_ids=compartment_ids,
        complete=not partial,
        incomplete_reason="; ".join(partial) if partial else None,
    )


def find_duplicates(instances: list[InstanceInfo], display_name: str) -> list[InstanceInfo]:
    """Return non-terminated instances that already carry ``display_name``.

    Display name is not unique in OCI — that is precisely why this check exists.
    Anything not yet ``TERMINATED`` counts, including ``STOPPED``: a stopped
    instance still holds its OCPU and memory allocation.
    """
    return [
        instance
        for instance in instances
        if instance.display_name == display_name and is_live_instance(instance.lifecycle_state)
    ]


def lookup_duplicates(
    gateway: OciGateway, *, compartment_id: str, display_name: str
) -> list[InstanceInfo]:
    """Ask OCI directly whether a live instance with this name exists.

    Scoped to the configured compartment on purpose: duplicate detection is
    about *this* tool's own instance, which it would always create here. The
    tenancy-wide sweep in :func:`measure_usage` covers the allowance question.
    """
    instances = gateway.list_instances(compartment_id, display_name=display_name)
    return find_duplicates(instances, display_name)
