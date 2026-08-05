"""Capacity report handling and tenancy usage measurement."""

from __future__ import annotations

import pytest

from oci_capacity_provisioner.capacity import order_domains, survey_capacity
from oci_capacity_provisioner.constants import A1_FLEX_SHAPE
from oci_capacity_provisioner.models import (
    CapacityObservation,
    CapacityStatus,
    InstanceInfo,
)
from oci_capacity_provisioner.testing import FakeOciGateway, Scenario
from oci_capacity_provisioner.usage import find_duplicates, lookup_duplicates, measure_usage
from tests.conftest import AD1, AD2, AD3, EXAMPLE_COMPARTMENT


def survey(gateway: FakeOciGateway, domains: list[str]):
    return survey_capacity(
        gateway,
        compartment_id=EXAMPLE_COMPARTMENT,
        availability_domains=domains,
        shape=A1_FLEX_SHAPE,
        ocpus=2.0,
        memory_gb=12.0,
    )


# ---------------------------------------------------------------------------
# Capacity report
# ---------------------------------------------------------------------------


def test_survey_reports_available_domains():
    gateway = FakeOciGateway(Scenario(capacity_available_in=[AD2]))
    result = survey(gateway, [AD1, AD2, AD3])
    assert result.supported
    assert result.available_domains == [AD2]
    assert set(result.unavailable_domains) == {AD1, AD3}


def test_missing_permission_downgrades_to_a_warning():
    """The report needs its own IAM permission; lacking it must not be fatal."""
    gateway = FakeOciGateway(Scenario(capacity_report_supported=False))
    result = survey(gateway, [AD1, AD2])
    assert not result.supported
    assert result.warning
    assert "Continuing without it" in result.warning


def test_unknown_availability_status_becomes_unknown():
    """The SDK maps unrecognised enum values to 'UNKNOWN_ENUM_VALUE'."""
    gateway = FakeOciGateway(Scenario())

    def odd_report(**_kwargs):
        return CapacityObservation(
            availability_domain=AD1, status=CapacityStatus.UNKNOWN, detail="UNKNOWN_ENUM_VALUE"
        )

    gateway.get_capacity_report = odd_report  # type: ignore[method-assign]
    result = survey(gateway, [AD1])
    assert result.observations[0].status is CapacityStatus.UNKNOWN


# ---------------------------------------------------------------------------
# Ordering
# ---------------------------------------------------------------------------


def test_available_domains_are_tried_first():
    gateway = FakeOciGateway(Scenario(capacity_available_in=[AD3]))
    ordered = order_domains([AD1, AD2, AD3], survey(gateway, [AD1, AD2, AD3]))
    assert ordered[0] == AD3


def test_ordering_never_drops_a_domain():
    """The report reorders work; it must never let the tool skip an attempt."""
    gateway = FakeOciGateway(Scenario(capacity_available_in=[]))
    ordered = order_domains([AD1, AD2, AD3], survey(gateway, [AD1, AD2, AD3]))
    assert sorted(ordered) == sorted([AD1, AD2, AD3])


def test_ordering_is_a_noop_without_a_survey():
    assert order_domains([AD1, AD2], None) == [AD1, AD2]


def test_ordering_is_a_noop_when_the_report_is_unsupported():
    gateway = FakeOciGateway(Scenario(capacity_report_supported=False))
    assert order_domains([AD1, AD2], survey(gateway, [AD1, AD2])) == [AD1, AD2]


# ---------------------------------------------------------------------------
# Usage measurement
# ---------------------------------------------------------------------------


def test_measure_totals_instances_and_volumes():
    gateway = FakeOciGateway(
        Scenario(
            compartment_id=EXAMPLE_COMPARTMENT,
            instances=[
                {
                    "id": "ocid1.instance.oc1.iad.a",
                    "display_name": "one",
                    "lifecycle_state": "RUNNING",
                    "availability_domain": AD1,
                    "shape": A1_FLEX_SHAPE,
                    "ocpus": 1,
                    "memory_in_gbs": 6,
                }
            ],
            volumes=[{"id": "ocid1.bootvolume.oc1.iad.a", "size_in_gbs": 50, "kind": "boot"}],
        )
    )
    snapshot = measure_usage(
        gateway, compartment_id=EXAMPLE_COMPARTMENT, availability_domains=[AD1]
    )
    assert snapshot.measured
    assert snapshot.usage.ocpus == 1
    assert snapshot.usage.storage_gb == 50


def test_no_availability_domains_fails_closed():
    """Boot volumes are listed per AD, so an empty list means an undercount."""
    gateway = FakeOciGateway(Scenario())
    snapshot = measure_usage(gateway, compartment_id=EXAMPLE_COMPARTMENT, availability_domains=[])
    assert not snapshot.measured
    assert snapshot.usage.unmeasured_reason is not None
    assert "availability domains" in snapshot.usage.unmeasured_reason


def test_instance_listing_failure_fails_closed():
    gateway = FakeOciGateway(Scenario())

    def boom(*_args, **_kwargs):
        raise RuntimeError("NotAuthorizedOrNotFound")

    gateway.list_instances = boom  # type: ignore[method-assign]
    snapshot = measure_usage(
        gateway, compartment_id=EXAMPLE_COMPARTMENT, availability_domains=[AD1]
    )
    assert not snapshot.measured
    assert snapshot.usage.unmeasured_reason is not None
    assert "list instances" in snapshot.usage.unmeasured_reason


def test_volume_listing_failure_fails_closed():
    gateway = FakeOciGateway(Scenario())

    def boom(*_args, **_kwargs):
        raise RuntimeError("NotAuthorizedOrNotFound")

    gateway.list_volumes = boom  # type: ignore[method-assign]
    snapshot = measure_usage(
        gateway, compartment_id=EXAMPLE_COMPARTMENT, availability_domains=[AD1]
    )
    assert not snapshot.measured
    assert snapshot.usage.unmeasured_reason is not None
    assert "list volumes" in snapshot.usage.unmeasured_reason


# ---------------------------------------------------------------------------
# Duplicate detection
# ---------------------------------------------------------------------------


def instance(name: str, state: str) -> InstanceInfo:
    return InstanceInfo(
        id=f"ocid1.instance.oc1.iad.{name}",
        display_name=name,
        lifecycle_state=state,
        availability_domain=AD1,
        shape=A1_FLEX_SHAPE,
        ocpus=1,
        memory_in_gbs=6,
    )


@pytest.mark.parametrize("state", ["RUNNING", "PROVISIONING", "STOPPED", "TERMINATING"])
def test_live_instances_are_duplicates(state: str):
    assert find_duplicates([instance("demo", state)], "demo")


def test_terminated_instances_are_not_duplicates():
    assert find_duplicates([instance("demo", "TERMINATED")], "demo") == []


def test_other_names_are_not_duplicates():
    assert find_duplicates([instance("other", "RUNNING")], "demo") == []


def test_lookup_uses_the_server_side_name_filter():
    gateway = FakeOciGateway(
        Scenario(
            compartment_id=EXAMPLE_COMPARTMENT,
            instances=[
                {
                    "id": "ocid1.instance.oc1.iad.a",
                    "display_name": "demo",
                    "lifecycle_state": "RUNNING",
                    "availability_domain": AD1,
                    "shape": A1_FLEX_SHAPE,
                    "ocpus": 1,
                    "memory_in_gbs": 6,
                },
                {
                    "id": "ocid1.instance.oc1.iad.b",
                    "display_name": "unrelated",
                    "lifecycle_state": "RUNNING",
                    "availability_domain": AD1,
                    "shape": A1_FLEX_SHAPE,
                    "ocpus": 1,
                    "memory_in_gbs": 6,
                },
            ],
        )
    )
    found = lookup_duplicates(gateway, compartment_id=EXAMPLE_COMPARTMENT, display_name="demo")
    assert [item.display_name for item in found] == ["demo"]
