"""Environment diagnosis."""

from __future__ import annotations

from typing import Any

import pytest

from oci_capacity_provisioner.config import build_config
from oci_capacity_provisioner.doctor import run_doctor
from oci_capacity_provisioner.models import CheckStatus
from oci_capacity_provisioner.testing import FakeOciGateway, Scenario
from tests.conftest import AD1, AD2, AD3, EXAMPLE_COMPARTMENT, EXAMPLE_SUBNET


def result_for(report, name: str):
    return next((r for r in report.results if r.name == name), None)


def scenario_with(**overrides: Any) -> Scenario:
    defaults: dict[str, Any] = {
        "compartment_id": EXAMPLE_COMPARTMENT,
        "subnet_id": EXAMPLE_SUBNET,
        "availability_domains": [AD1, AD2, AD3],
    }
    defaults.update(overrides)
    return Scenario(**defaults)


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


def test_healthy_environment_passes(config):
    report = run_doctor(config, FakeOciGateway(scenario_with()))
    assert report.ok, [r for r in report.failures]
    assert result_for(report, "oci.authentication").status is CheckStatus.PASS
    assert result_for(report, "compute.shape").status is CheckStatus.PASS
    assert result_for(report, "image.resolution").status is CheckStatus.PASS
    assert report.resolved_image is not None
    assert report.availability_domains == [AD1, AD2, AD3]


def test_offline_mode_skips_network_checks(config):
    report = run_doctor(config, None)
    assert result_for(report, "oci.online").status is CheckStatus.SKIP
    assert result_for(report, "oci.authentication") is None
    assert report.ok


def test_python_and_sdk_are_reported(config):
    report = run_doctor(config, None)
    assert result_for(report, "python.version").status is CheckStatus.PASS
    assert result_for(report, "oci.sdk").status is CheckStatus.PASS


# ---------------------------------------------------------------------------
# Network problems
# ---------------------------------------------------------------------------


def test_private_subnet_with_public_ip_requested_fails(config):
    """The most common first-run mistake, caught before any launch."""
    gateway = FakeOciGateway(scenario_with(subnet_prohibits_public_ip=True))
    report = run_doctor(config, gateway)
    check = result_for(report, "network.public_ip")
    assert check.status is CheckStatus.FAIL
    assert "private" in check.detail
    assert not report.ok


def test_private_subnet_is_fine_when_no_public_ip_is_wanted(config_document: dict):
    config_document["instance"]["assign_public_ip"] = False
    gateway = FakeOciGateway(scenario_with(subnet_prohibits_public_ip=True))
    report = run_doctor(build_config(config_document), gateway)
    assert result_for(report, "network.public_ip").status is CheckStatus.SKIP
    assert report.ok


def test_missing_internet_route_is_a_warning_not_a_failure(config):
    """The launch would still succeed; only reachability suffers."""
    gateway = FakeOciGateway(scenario_with(has_internet_route=False))
    report = run_doctor(config, gateway)
    assert result_for(report, "network.internet_route").status is CheckStatus.WARN
    assert report.ok


def test_unreadable_subnet_fails(config):
    gateway = FakeOciGateway(scenario_with())

    def boom(_subnet_id):
        raise RuntimeError("NotAuthorizedOrNotFound")

    gateway.get_subnet = boom  # type: ignore[method-assign]
    report = run_doctor(config, gateway)
    assert result_for(report, "network.subnet").status is CheckStatus.FAIL


# ---------------------------------------------------------------------------
# Identity problems
# ---------------------------------------------------------------------------


def test_authentication_failure_short_circuits_the_rest(config):
    gateway = FakeOciGateway(scenario_with())

    def boom():
        raise RuntimeError("NotAuthenticated")

    gateway.get_tenancy_name = boom  # type: ignore[method-assign]
    report = run_doctor(config, gateway)
    assert result_for(report, "oci.authentication").status is CheckStatus.FAIL
    assert result_for(report, "oci.online").status is CheckStatus.SKIP
    assert result_for(report, "network.subnet") is None
    assert not report.ok


# ---------------------------------------------------------------------------
# Availability domains
# ---------------------------------------------------------------------------


def test_configured_domain_absent_from_the_region_fails(config_document: dict):
    config_document["retry"]["availability_domains"] = ["Uocm:EU-FRANKFURT-1-AD-1"]
    report = run_doctor(build_config(config_document), FakeOciGateway(scenario_with()))
    check = result_for(report, "oci.availability_domains")
    assert check.status is CheckStatus.FAIL
    assert "Uocm:US-ASHBURN-AD-1" in check.remedy


def test_region_with_no_domains_fails(config):
    report = run_doctor(config, FakeOciGateway(scenario_with(availability_domains=[])))
    assert result_for(report, "oci.availability_domains").status is CheckStatus.FAIL


# ---------------------------------------------------------------------------
# Allowance
# ---------------------------------------------------------------------------


def test_exhausted_allowance_fails(config):
    gateway = FakeOciGateway(
        scenario_with(
            instances=[
                {
                    "id": "ocid1.instance.oc1.iad.aaaaaaaaother",
                    "display_name": "someone-elses",
                    "lifecycle_state": "RUNNING",
                    "availability_domain": AD1,
                    "shape": "VM.Standard.A1.Flex",
                    "ocpus": 2,
                    "memory_in_gbs": 12,
                }
            ]
        )
    )
    report = run_doctor(config, gateway)
    projection = [r for r in report.results if r.name == "allowance.projection"]
    assert any(r.status is CheckStatus.FAIL for r in projection)
    assert not report.ok


def test_unmeasurable_usage_fails_closed(config):
    gateway = FakeOciGateway(scenario_with())

    def boom(*_args, **_kwargs):
        raise RuntimeError("permission denied")

    gateway.list_instances = boom  # type: ignore[method-assign]
    report = run_doctor(config, gateway)
    assert result_for(report, "allowance.measurement").status is CheckStatus.FAIL
    assert not report.ok


def test_existing_same_named_instance_warns_rather_than_fails(config):
    """`launch` treats it as a safe no-op, so it must not block the command."""
    gateway = FakeOciGateway(
        scenario_with(
            instances=[
                {
                    "id": "ocid1.instance.oc1.iad.aaaaaaaamine",
                    "display_name": config.instance.display_name,
                    "lifecycle_state": "RUNNING",
                    "availability_domain": AD1,
                    "shape": "VM.Standard.A1.Flex",
                    "ocpus": 2,
                    "memory_in_gbs": 12,
                }
            ]
        )
    )
    report = run_doctor(config, gateway)
    assert result_for(report, "duplicate.instance").status is CheckStatus.WARN
    # The projection must not fail just because the existing instance uses the
    # allowance: `launch` is going to be a no-op.
    assert result_for(report, "allowance.projection").status is CheckStatus.SKIP
    assert report.ok


def test_same_name_in_another_compartment_still_counts_toward_allowance(config, monkeypatch):
    gateway = FakeOciGateway(
        scenario_with(
            instances=[
                {
                    "id": "ocid1.instance.oc1.iad.aaaaaaaamine",
                    "display_name": config.instance.display_name,
                    "lifecycle_state": "RUNNING",
                    "availability_domain": AD1,
                    "shape": "VM.Standard.A1.Flex",
                    "ocpus": 2,
                    "memory_in_gbs": 12,
                }
            ]
        )
    )
    list_instances = gateway.list_instances

    def list_only_in_root(compartment_id, *, display_name=None):
        if compartment_id == gateway.tenancy_id:
            return list_instances(compartment_id, display_name=display_name)
        return []

    monkeypatch.setattr(gateway, "list_instances", list_only_in_root)
    report = run_doctor(config, gateway)
    assert result_for(report, "duplicate.instance").status is CheckStatus.PASS
    assert result_for(report, "allowance.projection").status is CheckStatus.FAIL


def test_doctor_measures_storage_over_all_region_domains(config_document: dict):
    """Restricting retry.availability_domains must not undercount storage in doctor."""
    config_document["retry"]["availability_domains"] = [AD1]
    gateway = FakeOciGateway(scenario_with())
    seen: list[list[str]] = []
    original = gateway.list_volumes

    def spy(compartment_id, availability_domains):
        seen.append(list(availability_domains))
        return original(compartment_id, availability_domains)

    gateway.list_volumes = spy  # type: ignore[method-assign]
    report = run_doctor(build_config(config_document), gateway)

    assert report.availability_domains == [AD1]
    assert seen
    for domains in seen:
        assert set(domains) == {AD1, AD2, AD3}


# ---------------------------------------------------------------------------
# Local runtime state
# ---------------------------------------------------------------------------


def test_free_lock_passes(config):
    report = run_doctor(config, FakeOciGateway(scenario_with()))
    assert result_for(report, "runtime.lock").status is CheckStatus.PASS


def test_our_own_lock_is_not_a_conflict(config, tmp_path, monkeypatch):
    """`launch` takes the lock before diagnosing, so seeing it is expected."""
    from oci_capacity_provisioner.locking import RunLock

    monkeypatch.setenv("OCI_CAPACITY_STATE_DIR", str(tmp_path / "lockdir"))
    lock = RunLock(display_name=config.instance.display_name)
    lock.acquire()
    try:
        report = run_doctor(config, FakeOciGateway(scenario_with()))
        assert result_for(report, "runtime.lock").status is CheckStatus.PASS
        assert report.ok
    finally:
        lock.release()


def test_a_lock_held_by_another_live_process_fails(config, tmp_path, monkeypatch):
    """A different PID running its recorded command means a real conflict."""
    import json
    import os
    import platform

    from oci_capacity_provisioner.locking import RunLock, process_command
    from oci_capacity_provisioner.state import utc_now

    monkeypatch.setenv("OCI_CAPACITY_STATE_DIR", str(tmp_path / "lockdir"))
    lock = RunLock(display_name=config.instance.display_name)
    lock.directory.mkdir(parents=True, exist_ok=True)
    # Point at the parent process: alive, real command line, not us.
    other_pid = os.getppid()
    lock.meta_path.write_text(
        json.dumps(
            {
                "pid": other_pid,
                "hostname": platform.node(),
                "started_at": utc_now().isoformat(),
                "command": process_command(other_pid) or "other-process",
                "display_name": config.instance.display_name,
            }
        ),
        encoding="utf-8",
    )
    report = run_doctor(config, FakeOciGateway(scenario_with()))
    assert result_for(report, "runtime.lock").status is CheckStatus.FAIL
    assert not report.ok


# ---------------------------------------------------------------------------
# Presentation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "scenario_kwargs",
    [
        {"subnet_prohibits_public_ip": True},
        {"availability_domains": []},
        {"has_internet_route": False},
    ],
)
def test_every_problem_carries_a_remedy(config, scenario_kwargs: dict):
    report = run_doctor(config, FakeOciGateway(scenario_with(**scenario_kwargs)))
    for result in report.results:
        if result.status is CheckStatus.FAIL:
            assert result.remedy, f"{result.name} failed with no remedy"


def test_ocids_are_masked_in_output(config):
    report = run_doctor(config, FakeOciGateway(scenario_with()))
    rendered = " ".join(f"{r.detail} {r.remedy or ''}" for r in report.results)
    assert EXAMPLE_SUBNET not in rendered
    assert EXAMPLE_COMPARTMENT not in rendered


def test_internet_gateway_in_another_compartment_is_not_a_false_alarm(config):
    """A VCN in a shared network compartment is a very common OCI layout.

    ListInternetGateways is compartment-scoped, so searching only the instance
    compartment reported a correctly-routed subnet as having no gateway.
    """
    gateway = FakeOciGateway(scenario_with())
    seen: list[str] = []
    original = gateway.check_internet_route

    def spy(subnet, compartment_id):
        seen.append(subnet.compartment_id)
        return original(subnet, compartment_id)

    gateway.check_internet_route = spy  # type: ignore[method-assign]
    run_doctor(config, gateway)
    assert seen, "the route check never ran"
    assert seen[0], "the subnet's own compartment must be available to the check"


def test_unlistable_gateways_are_reported_as_unconfirmed_not_absent(config):
    """'Cannot tell' must never be rendered as 'definitely broken'."""
    from oci_capacity_provisioner.models import InternetRouteStatus

    gateway = FakeOciGateway(scenario_with())
    gateway.check_internet_route = lambda subnet, compartment_id: InternetRouteStatus(  # type: ignore[method-assign]
        None, "No enabled internet gateway was visible in the compartments checked."
    )
    report = run_doctor(config, gateway)
    check = result_for(report, "network.internet_route")
    assert check.status is CheckStatus.WARN
    assert report.ok, "an unconfirmable route must not block the launch"


def test_doctor_skips_resource_checks_when_required_ocids_are_unset(ssh_key_path):
    """Running `doctor` before `init` must skip missing-OCID lookups cleanly."""
    empty_config = build_config(
        {
            "oci": {"region": "us-ashburn-1", "compartment_id": "", "subnet_id": ""},
            "instance": {"ssh_public_key_path": str(ssh_key_path)},
        }
    )
    gateway = FakeOciGateway(scenario_with())
    called: list[str] = []

    def fail_if_called(name: str):
        def _boom(*_args, **_kwargs):
            called.append(name)
            raise AssertionError(f"{name} should not be called with an empty OCID")

        return _boom

    gateway.list_availability_domains = fail_if_called("list_availability_domains")  # type: ignore[method-assign]
    gateway.get_subnet = fail_if_called("get_subnet")  # type: ignore[method-assign]
    gateway.list_images = fail_if_called("list_images")  # type: ignore[method-assign]
    gateway.list_instances = fail_if_called("list_instances")  # type: ignore[method-assign]

    report = run_doctor(empty_config, gateway)
    assert not called
    assert result_for(report, "oci.compartment_id").status is CheckStatus.FAIL
    assert result_for(report, "oci.subnet_id").status is CheckStatus.FAIL
    for skipped in (
        "oci.compartment",
        "oci.availability_domains",
        "network.subnet",
        "compute.shape",
        "image.resolution",
        "allowance.measurement",
    ):
        assert result_for(report, skipped).status is CheckStatus.SKIP
