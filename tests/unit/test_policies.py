"""Cost guardrails.

These tests exist to make it hard to accidentally ship a change that lets a
launch through when it should not. They cover the three ways that can happen:
the ceiling is wrong, the accounting is wrong, or an unmeasurable tenancy is
treated as an empty one.
"""

from __future__ import annotations

import pytest

from oci_capacity_provisioner.constants import A1_FLEX_SHAPE
from oci_capacity_provisioner.models import InstanceInfo, VolumeUsage
from oci_capacity_provisioner.policies import (
    DEFAULT_POLICY,
    ResourceUsage,
    evaluate_guardrails,
    is_consuming_instance,
    is_consuming_volume,
    is_live_instance,
    summarise_usage,
)


def instance(
    state: str = "RUNNING",
    *,
    ocpus: float = 1.0,
    memory: float = 6.0,
    shape: str = A1_FLEX_SHAPE,
    name: str = "existing",
) -> InstanceInfo:
    return InstanceInfo(
        id=f"ocid1.instance.oc1.iad.fake{name}",
        display_name=name,
        lifecycle_state=state,
        availability_domain="Uocm:US-ASHBURN-AD-1",
        shape=shape,
        ocpus=ocpus,
        memory_in_gbs=memory,
    )


def volume(size: float, state: str = "AVAILABLE", kind: str = "boot") -> VolumeUsage:
    return VolumeUsage(
        id=f"ocid1.{kind}volume.oc1.iad.fake",
        display_name="vol",
        size_in_gbs=size,
        lifecycle_state=state,
        kind=kind,  # type: ignore[arg-type]
    )


def empty_usage() -> ResourceUsage:
    return ResourceUsage(ocpus=0.0, memory_gb=0.0, storage_gb=0.0, instance_count=0, volume_count=0)


# ---------------------------------------------------------------------------
# The policy values themselves
# ---------------------------------------------------------------------------


def test_policy_matches_oracles_published_always_free_allowance():
    """Oracle's current wording is 2 OCPUs / 12 GB, not the widely-repeated 4/24."""
    assert DEFAULT_POLICY.max_total_ocpus == 2
    assert DEFAULT_POLICY.max_total_memory_gb == 12
    assert DEFAULT_POLICY.max_total_storage_gb == 200
    assert DEFAULT_POLICY.min_boot_volume_gb == 50
    assert DEFAULT_POLICY.shape == A1_FLEX_SHAPE


# ---------------------------------------------------------------------------
# Lifecycle accounting
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "state",
    [
        "MOVING",
        "PROVISIONING",
        "RUNNING",
        "STARTING",
        "STOPPING",
        "STOPPED",
        "CREATING_IMAGE",
        "TERMINATING",
    ],
)
def test_non_terminated_states_consume_the_allowance(state: str):
    """A STOPPED instance still holds its OCPUs; only TERMINATED frees them."""
    assert is_consuming_instance(state)
    assert is_live_instance(state)


def test_terminated_instances_are_free():
    assert not is_consuming_instance("TERMINATED")
    assert not is_live_instance("TERMINATED")


def test_lifecycle_check_is_case_insensitive():
    assert is_live_instance("running")
    assert not is_live_instance("terminated")


@pytest.mark.parametrize("state", [None, "", "SOME_STATE_ORACLE_ADDS_LATER"])
def test_unknown_or_missing_lifecycle_states_fail_closed(state):
    """An allowlist here would be a fail-open in the two most critical predicates.

    If Oracle adds an instance state — it has before — an allowlist would treat
    it as free: a same-named instance in that state would not block a launch,
    and its OCPUs would not count against the allowance. Only TERMINATED
    definitively releases resources, so everything else counts.
    """
    assert is_live_instance(state)
    assert is_consuming_instance(state)


def test_unknown_volume_states_also_fail_closed():
    assert is_consuming_volume("SOME_STATE_ORACLE_ADDS_LATER")
    assert not is_consuming_volume("TERMINATED")


def test_summarise_counts_only_a1_instances():
    usage = summarise_usage(
        [
            instance(ocpus=1, memory=6),
            instance(ocpus=8, memory=64, shape="VM.Standard.E4.Flex", name="amd"),
            instance("TERMINATED", ocpus=2, memory=12, name="gone"),
        ],
        [],
    )
    assert usage.ocpus == 1
    assert usage.memory_gb == 6
    assert usage.instance_count == 1


def test_summarise_counts_boot_and_block_volumes_together():
    usage = summarise_usage(
        [], [volume(50), volume(100, kind="block"), volume(50, state="TERMINATED")]
    )
    assert usage.storage_gb == 150
    assert usage.volume_count == 2


# ---------------------------------------------------------------------------
# Guardrail decisions
# ---------------------------------------------------------------------------


def test_request_within_the_allowance_is_allowed():
    decision = evaluate_guardrails(
        requested_shape=A1_FLEX_SHAPE,
        requested_ocpus=2,
        requested_memory_gb=12,
        requested_boot_volume_gb=50,
        usage=empty_usage(),
    )
    assert decision.allowed
    assert decision.violations == []
    assert decision.projected_ocpus == 2


def test_ocpu_ceiling_blocks_the_request():
    decision = evaluate_guardrails(
        requested_shape=A1_FLEX_SHAPE,
        requested_ocpus=3,
        requested_memory_gb=12,
        requested_boot_volume_gb=50,
        usage=empty_usage(),
    )
    assert not decision.allowed
    assert any("OCPU" in violation for violation in decision.violations)


def test_existing_instances_count_toward_the_ceiling():
    """The limit is tenancy-wide, not per-request."""
    usage = summarise_usage([instance(ocpus=1, memory=6)], [])
    decision = evaluate_guardrails(
        requested_shape=A1_FLEX_SHAPE,
        requested_ocpus=2,
        requested_memory_gb=12,
        requested_boot_volume_gb=50,
        usage=usage,
    )
    assert not decision.allowed
    assert decision.projected_ocpus == 3
    assert decision.projected_memory_gb == 18


def test_memory_ceiling_blocks_the_request():
    decision = evaluate_guardrails(
        requested_shape=A1_FLEX_SHAPE,
        requested_ocpus=1,
        requested_memory_gb=24,
        requested_boot_volume_gb=50,
        usage=empty_usage(),
    )
    assert not decision.allowed
    assert any("memory" in violation for violation in decision.violations)


def test_storage_ceiling_counts_existing_volumes():
    usage = summarise_usage([], [volume(180)])
    decision = evaluate_guardrails(
        requested_shape=A1_FLEX_SHAPE,
        requested_ocpus=1,
        requested_memory_gb=6,
        requested_boot_volume_gb=50,
        usage=usage,
    )
    assert not decision.allowed
    assert any("storage" in violation for violation in decision.violations)


def test_boot_volume_below_the_service_minimum_is_rejected():
    decision = evaluate_guardrails(
        requested_shape=A1_FLEX_SHAPE,
        requested_ocpus=1,
        requested_memory_gb=6,
        requested_boot_volume_gb=20,
        usage=empty_usage(),
    )
    assert not decision.allowed
    assert any("minimum" in violation for violation in decision.violations)


def test_boot_volume_above_the_allowance_is_rejected():
    decision = evaluate_guardrails(
        requested_shape=A1_FLEX_SHAPE,
        requested_ocpus=1,
        requested_memory_gb=6,
        requested_boot_volume_gb=250,
        usage=empty_usage(),
    )
    assert not decision.allowed


def test_non_allowlisted_shape_is_rejected():
    decision = evaluate_guardrails(
        requested_shape="VM.Standard.E4.Flex",
        requested_ocpus=1,
        requested_memory_gb=6,
        requested_boot_volume_gb=50,
        usage=empty_usage(),
    )
    assert not decision.allowed
    assert any("not permitted" in violation for violation in decision.violations)


def test_instance_count_ceiling():
    usage = ResourceUsage(
        ocpus=0.0, memory_gb=0.0, storage_gb=0.0, instance_count=2, volume_count=0
    )
    decision = evaluate_guardrails(
        requested_shape=A1_FLEX_SHAPE,
        requested_ocpus=1,
        requested_memory_gb=6,
        requested_boot_volume_gb=50,
        usage=usage,
    )
    assert not decision.allowed
    assert any("at most" in violation for violation in decision.violations)


# ---------------------------------------------------------------------------
# Fail-closed behaviour
# ---------------------------------------------------------------------------


def test_unmeasurable_usage_blocks_the_launch():
    """Not knowing what exists must never be treated as nothing existing."""
    decision = evaluate_guardrails(
        requested_shape=A1_FLEX_SHAPE,
        requested_ocpus=1,
        requested_memory_gb=6,
        requested_boot_volume_gb=50,
        usage=ResourceUsage.unmeasurable("permission denied listing instances"),
    )
    assert not decision.allowed
    assert any("could not be determined" in violation for violation in decision.violations)
    assert any("permission denied" in violation for violation in decision.violations)


def test_no_flag_exists_to_bypass_the_guardrail():
    """Guard against a future 'just let me through' option being added.

    The ceilings are constants on a frozen dataclass with no setters and no
    environment hooks; if that ever changes, this test should be revisited
    deliberately rather than silently.
    """
    import dataclasses

    with pytest.raises(dataclasses.FrozenInstanceError):
        DEFAULT_POLICY.max_total_ocpus = 99  # type: ignore[misc]
    field_names = {f.name for f in dataclasses.fields(DEFAULT_POLICY)}
    assert not {name for name in field_names if "allow" in name or "bypass" in name}
