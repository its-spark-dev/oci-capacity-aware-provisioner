"""Measuring what a tenancy is already consuming.

The guardrails in :mod:`oci_capacity_provisioner.policies` are pure functions
over a :class:`~oci_capacity_provisioner.policies.ResourceUsage`. This module is
the impure half: it asks OCI what exists right now.

It fails *closed*. If any part of the measurement cannot be completed — no
availability domains to enumerate boot volumes in, a permission error listing
instances — the returned usage is marked unmeasured, and every guardrail then
refuses the launch. Guessing here would mean guessing about someone's bill.
"""

from __future__ import annotations

from dataclasses import dataclass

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


@dataclass(frozen=True, slots=True)
class UsageSnapshot:
    """Measured usage plus the raw records the numbers came from."""

    usage: ResourceUsage
    instances: list[InstanceInfo]
    volumes: list[VolumeUsage]

    @property
    def measured(self) -> bool:
        return self.usage.measured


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
    """
    if not availability_domains:
        return UsageSnapshot(
            usage=ResourceUsage.unmeasurable(
                "no availability domains were resolved, so boot volumes cannot be enumerated"
            ),
            instances=[],
            volumes=[],
        )

    try:
        instances = gateway.list_instances(compartment_id)
    except Exception as exc:  # noqa: BLE001 - converted into a fail-closed result
        classified = classify_exception(exc)
        return UsageSnapshot(
            usage=ResourceUsage.unmeasurable(
                f"could not list instances: {classified.category}"
                f"{f' / {classified.code}' if classified.code else ''}"
            ),
            instances=[],
            volumes=[],
        )

    try:
        volumes = gateway.list_volumes(compartment_id, availability_domains)
    except Exception as exc:  # noqa: BLE001 - converted into a fail-closed result
        classified = classify_exception(exc)
        return UsageSnapshot(
            usage=ResourceUsage.unmeasurable(
                f"could not list volumes: {classified.category}"
                f"{f' / {classified.code}' if classified.code else ''}"
            ),
            instances=instances,
            volumes=[],
        )

    return UsageSnapshot(
        usage=summarise_usage(instances, volumes, policy=policy),
        instances=instances,
        volumes=volumes,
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
    """Ask OCI directly whether a live instance with this name exists."""
    instances = gateway.list_instances(compartment_id, display_name=display_name)
    return find_duplicates(instances, display_name)
