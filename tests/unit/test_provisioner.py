"""The provisioning state machine.

These are the tests that hold the product's promises: rotate on capacity
shortages, stop instantly on success, never double-create, never exceed the
allowance, and never keep going after an error it does not understand.
"""

from __future__ import annotations

import threading
from typing import Any

import pytest

from oci_capacity_provisioner.config import build_config
from oci_capacity_provisioner.errors import (
    ErrorCategory,
    GuardrailViolation,
    PrecheckError,
    classify_exception,
)
from oci_capacity_provisioner.provisioner import (
    Provisioner,
    ShutdownRequested,
    ShutdownSignal,
)
from oci_capacity_provisioner.state import StateStore
from oci_capacity_provisioner.testing import FakeOciGateway, Scenario
from oci_capacity_provisioner.testing.fake_gateway import ScenarioAttempt
from oci_capacity_provisioner.validators import SshKeyError
from tests.conftest import AD1, AD2, AD3, EXAMPLE_COMPARTMENT, EXAMPLE_SUBNET


@pytest.fixture
def make_provisioner(config, state_store: StateStore):
    def _build(scenario: Scenario, **kwargs) -> tuple[Provisioner, FakeOciGateway]:
        gateway = FakeOciGateway(scenario)
        provisioner = Provisioner(
            config=kwargs.pop("config", config),
            gateway=gateway,
            state_store=state_store,
            shutdown=kwargs.pop("shutdown", ShutdownSignal()),
            use_capacity_report=kwargs.pop("use_capacity_report", False),
        )
        return provisioner, gateway

    return _build


def base_scenario(**overrides: Any) -> Scenario:
    defaults: dict[str, Any] = {
        "compartment_id": EXAMPLE_COMPARTMENT,
        "subnet_id": EXAMPLE_SUBNET,
        "availability_domains": [AD1, AD2, AD3],
    }
    defaults.update(overrides)
    return Scenario(**defaults)


# ---------------------------------------------------------------------------
# The headline behaviour
# ---------------------------------------------------------------------------


def test_rotates_availability_domains_and_stops_on_the_first_success(make_provisioner):
    """AD-1 and AD-2 are full, AD-3 has room: three attempts, then stop."""
    scenario = base_scenario(
        attempts=[
            ScenarioAttempt(availability_domain=AD1, result="capacity"),
            ScenarioAttempt(availability_domain=AD2, result="capacity"),
            ScenarioAttempt(availability_domain=AD3, result="success"),
        ]
    )
    provisioner, gateway = make_provisioner(scenario)
    outcome = provisioner.run(single_round=True)

    assert outcome.succeeded
    assert outcome.instance is not None
    assert outcome.instance.lifecycle_state == "RUNNING"
    assert outcome.instance.availability_domain == AD3
    assert [call.availability_domain for call in gateway.launch_calls] == [AD1, AD2, AD3]


def test_success_stops_immediately_without_trying_later_domains(make_provisioner):
    scenario = base_scenario(attempts=[ScenarioAttempt(availability_domain=AD1, result="success")])
    provisioner, gateway = make_provisioner(scenario)
    outcome = provisioner.run(single_round=True)

    assert outcome.succeeded
    assert len(gateway.launch_calls) == 1


def test_public_ip_is_returned_on_success(make_provisioner):
    scenario = base_scenario(attempts=[ScenarioAttempt(result="success")])
    provisioner, _ = make_provisioner(scenario)
    outcome = provisioner.run(single_round=True)
    assert outcome.vnic is not None
    assert outcome.vnic.public_ip == "203.0.113.42"


def test_once_stops_after_a_single_round(make_provisioner):
    """No second round, no sleeping, one attempt per domain."""
    provisioner, gateway = make_provisioner(base_scenario())
    outcome = provisioner.run(single_round=True)

    assert not outcome.succeeded
    assert outcome.rounds == 1
    assert len(gateway.launch_calls) == 3


# ---------------------------------------------------------------------------
# Duplicate prevention
# ---------------------------------------------------------------------------


def test_existing_instance_short_circuits_the_run(make_provisioner, config):
    scenario = base_scenario(
        instances=[
            {
                "id": "ocid1.instance.oc1.iad.aaaaaaaaexisting",
                "display_name": config.instance.display_name,
                "lifecycle_state": "RUNNING",
                "availability_domain": AD1,
                "shape": "VM.Standard.A1.Flex",
                "ocpus": 2,
                "memory_in_gbs": 12,
            }
        ]
    )
    provisioner, gateway = make_provisioner(scenario)
    outcome = provisioner.run()

    assert outcome.succeeded
    assert outcome.already_existed
    assert gateway.launch_calls == []


@pytest.mark.parametrize("state", ["PROVISIONING", "STARTING", "RUNNING", "STOPPING", "STOPPED"])
def test_any_non_terminated_state_counts_as_a_duplicate(make_provisioner, config, state: str):
    scenario = base_scenario(
        instances=[
            {
                "id": "ocid1.instance.oc1.iad.aaaaaaaaexisting",
                "display_name": config.instance.display_name,
                "lifecycle_state": state,
                "availability_domain": AD1,
                "shape": "VM.Standard.A1.Flex",
                "ocpus": 1,
                "memory_in_gbs": 6,
            }
        ]
    )
    provisioner, gateway = make_provisioner(scenario)
    assert provisioner.run().already_existed
    assert gateway.launch_calls == []


def test_terminated_instance_does_not_block_a_new_launch(make_provisioner, config):
    scenario = base_scenario(
        instances=[
            {
                "id": "ocid1.instance.oc1.iad.aaaaaaaagone",
                "display_name": config.instance.display_name,
                "lifecycle_state": "TERMINATED",
                "availability_domain": AD1,
                "shape": "VM.Standard.A1.Flex",
                "ocpus": 2,
                "memory_in_gbs": 12,
            }
        ],
        attempts=[ScenarioAttempt(result="success")],
    )
    provisioner, gateway = make_provisioner(scenario)
    outcome = provisioner.run(single_round=True)
    assert outcome.succeeded
    assert not outcome.already_existed
    assert len(gateway.launch_calls) == 1


def test_duplicate_check_runs_before_every_request(make_provisioner):
    """A run can last two days; the check cannot be a one-off at startup."""
    scenario = base_scenario()
    provisioner, gateway = make_provisioner(scenario)
    calls: list[str | None] = []
    original = gateway.list_instances

    def spy(compartment_id, *, display_name=None):
        calls.append(display_name)
        return original(compartment_id, display_name=display_name)

    gateway.list_instances = spy
    provisioner.run(single_round=True)

    named_lookups = [name for name in calls if name is not None]
    assert len(named_lookups) >= len(gateway.launch_calls)


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------


def test_each_domain_gets_its_own_token(make_provisioner):
    provisioner, gateway = make_provisioner(base_scenario())
    provisioner.run(single_round=True)
    tokens = [call.idempotency_token for call in gateway.launch_calls]
    assert len(set(tokens)) == len(tokens)


def test_timeout_reconciles_against_oci_before_continuing(make_provisioner, config):
    """A timed-out launch may have created the instance; ask, do not assume."""
    scenario = base_scenario(attempts=[ScenarioAttempt(availability_domain=AD1, result="timeout")])
    provisioner, gateway = make_provisioner(scenario)

    original = gateway.list_instances
    reconciled: list[bool] = []

    def spy(compartment_id, *, display_name=None):
        if gateway.launch_calls:
            reconciled.append(True)
            # Simulate the launch having landed server-side after the timeout.
            gateway.scenario.instances = [
                {
                    "id": "ocid1.instance.oc1.iad.aaaaaaaalanded",
                    "display_name": config.instance.display_name,
                    "lifecycle_state": "RUNNING",
                    "availability_domain": AD1,
                    "shape": "VM.Standard.A1.Flex",
                    "ocpus": 2,
                    "memory_in_gbs": 12,
                }
            ]
            gateway._instances = [
                FakeOciGateway._instance_from_payload(gateway.scenario.instances[0])
            ]
            gateway.list_instances = original
        return original(compartment_id, display_name=display_name)

    gateway.list_instances = spy
    outcome = provisioner.run(single_round=True)

    assert reconciled
    assert outcome.succeeded
    assert outcome.already_existed
    assert len(gateway.launch_calls) == 1


def test_timeout_with_clean_reconcile_retries_with_same_token(make_provisioner, monkeypatch):
    """When reconciliation confirms no instance was created, retry instead of failing fatally."""
    from oci_capacity_provisioner import provisioner as provisioner_module

    monkeypatch.setattr(provisioner_module, "transient_backoff", lambda _attempt: 0.0)
    scenario = base_scenario(
        attempts=[
            ScenarioAttempt(availability_domain=AD1, result="timeout"),
            ScenarioAttempt(availability_domain=AD1, result="success"),
        ]
    )
    provisioner, gateway = make_provisioner(scenario)
    outcome = provisioner.run(single_round=True)

    assert outcome.succeeded
    assert not outcome.fatal
    assert len(gateway.launch_calls) == 2
    assert gateway.launch_calls[0].idempotency_token == gateway.launch_calls[1].idempotency_token


def test_timeout_exhausting_retries_moves_to_next_domain(make_provisioner, monkeypatch):
    """Exhausting per-domain timeout retries moves on rather than terminating fatally."""
    from oci_capacity_provisioner import provisioner as provisioner_module

    monkeypatch.setattr(provisioner_module, "transient_backoff", lambda _attempt: 0.0)
    scenario = base_scenario(
        attempts=[
            ScenarioAttempt(availability_domain=AD1, result="timeout"),
            ScenarioAttempt(availability_domain=AD1, result="timeout"),
            ScenarioAttempt(availability_domain=AD1, result="timeout"),
            ScenarioAttempt(availability_domain=AD1, result="timeout"),
            ScenarioAttempt(availability_domain=AD2, result="success"),
        ]
    )
    provisioner, gateway = make_provisioner(scenario)
    outcome = provisioner.run(single_round=True)

    assert outcome.succeeded
    assert not outcome.fatal
    assert outcome.instance is not None
    assert outcome.instance.availability_domain == AD2
    assert len(gateway.launch_calls) == 5


def test_duplicate_check_timeout_retries_without_launching_blind(make_provisioner, monkeypatch):
    """A timeout during the pre-launch duplicate check backs off and retries safely."""
    from oci_capacity_provisioner import provisioner as provisioner_module

    monkeypatch.setattr(provisioner_module, "transient_backoff", lambda _attempt: 0.0)
    scenario = base_scenario(attempts=[ScenarioAttempt(availability_domain=AD1, result="success")])
    provisioner, gateway = make_provisioner(scenario)

    original = gateway.list_instances
    named_calls = 0

    def flaky(compartment_id, *, display_name=None):
        nonlocal named_calls
        if display_name is not None:
            named_calls += 1
            if named_calls == 2:
                raise TimeoutError("read timed out during duplicate check")
        return original(compartment_id, display_name=display_name)

    gateway.list_instances = flaky
    outcome = provisioner.run(single_round=True)

    assert outcome.succeeded
    assert not outcome.fatal
    assert len(gateway.launch_calls) == 1


def test_invalidated_retry_token_rotates_and_retries(make_provisioner):
    scenario = base_scenario(
        attempts=[
            ScenarioAttempt(
                availability_domain=AD1,
                result="error",
                status=409,
                code="InvalidatedRetryToken",
                message="The provided retry token was used in an earlier request.",
            ),
            ScenarioAttempt(availability_domain=AD1, result="success"),
        ]
    )
    provisioner, gateway = make_provisioner(scenario)
    outcome = provisioner.run(single_round=True)

    assert outcome.succeeded
    assert len(gateway.launch_calls) == 2
    assert gateway.launch_calls[0].idempotency_token != gateway.launch_calls[1].idempotency_token


# ---------------------------------------------------------------------------
# Fatal errors stop the run
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (401, "NotAuthenticated"),
        (403, "NotAuthorized"),
        (400, "LimitExceeded"),
        (400, "InvalidParameter"),
        (404, "NotAuthorizedOrNotFound"),
    ],
)
def test_fatal_errors_stop_immediately(make_provisioner, status: int, code: str):
    scenario = base_scenario(
        attempts=[
            ScenarioAttempt(
                availability_domain=AD1, result="error", status=status, code=code, message="denied"
            )
        ]
    )
    provisioner, gateway = make_provisioner(scenario)
    outcome = provisioner.run()

    assert not outcome.succeeded
    assert len(gateway.launch_calls) == 1


def test_unknown_error_stops_the_run(make_provisioner):
    """Failing closed on the unrecognised case, end to end."""
    scenario = base_scenario(
        attempts=[
            ScenarioAttempt(
                availability_domain=AD1, result="error", status=418, code="Teapot", message="?"
            )
        ]
    )
    provisioner, gateway = make_provisioner(scenario)
    assert not provisioner.run().succeeded
    assert len(gateway.launch_calls) == 1


def test_capacity_error_does_not_stop_the_run(make_provisioner):
    provisioner, gateway = make_provisioner(base_scenario())
    provisioner.run(single_round=True)
    assert len(gateway.launch_calls) == 3


# ---------------------------------------------------------------------------
# Guardrails
# ---------------------------------------------------------------------------


def test_guardrail_violation_prevents_any_request(make_provisioner, config_document: dict):
    """Existing usage plus the request exceeds the allowance: send nothing."""
    config_document["instance"]["ocpus"] = 2
    config = build_config(config_document)
    scenario = base_scenario(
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
        ],
        attempts=[ScenarioAttempt(result="success")],
    )
    provisioner, gateway = make_provisioner(scenario, config=config)
    with pytest.raises(GuardrailViolation):
        provisioner.run()
    assert gateway.launch_calls == []


def test_unmeasurable_usage_prevents_any_request(make_provisioner):
    scenario = base_scenario(attempts=[ScenarioAttempt(result="success")])
    provisioner, gateway = make_provisioner(scenario)

    def boom(*_args, **_kwargs):
        raise RuntimeError("no permission to list volumes")

    gateway.list_volumes = boom
    with pytest.raises(GuardrailViolation, match="could not be determined"):
        provisioner.run()
    assert gateway.launch_calls == []


def test_storage_ceiling_prevents_any_request(make_provisioner):
    scenario = base_scenario(
        volumes=[{"id": "ocid1.bootvolume.oc1.iad.a", "size_in_gbs": 190, "kind": "boot"}],
        attempts=[ScenarioAttempt(result="success")],
    )
    provisioner, gateway = make_provisioner(scenario)
    with pytest.raises(GuardrailViolation, match="storage"):
        provisioner.run()
    assert gateway.launch_calls == []


# ---------------------------------------------------------------------------
# Pre-flight resolution
# ---------------------------------------------------------------------------


def test_configured_domain_not_in_the_region_is_rejected(make_provisioner, config_document: dict):
    config_document["retry"]["availability_domains"] = ["Uocm:EU-FRANKFURT-1-AD-1"]
    provisioner, gateway = make_provisioner(base_scenario(), config=build_config(config_document))
    with pytest.raises(PrecheckError, match="not present"):
        provisioner.run()
    assert gateway.launch_calls == []


def test_configured_domains_restrict_the_rotation(make_provisioner, config_document: dict):
    config_document["retry"]["availability_domains"] = [AD2]
    provisioner, gateway = make_provisioner(base_scenario(), config=build_config(config_document))
    provisioner.run(single_round=True)
    assert [call.availability_domain for call in gateway.launch_calls] == [AD2]


def test_missing_ssh_key_prevents_any_request(make_provisioner, config_document: dict):
    config_document["instance"]["ssh_public_key_path"] = "/nonexistent/key.pub"
    provisioner, gateway = make_provisioner(base_scenario(), config=build_config(config_document))
    with pytest.raises(SshKeyError):
        provisioner.run()
    assert gateway.launch_calls == []


# ---------------------------------------------------------------------------
# Capacity report
# ---------------------------------------------------------------------------


def test_capacity_report_reorders_but_never_skips_domains(make_provisioner):
    scenario = base_scenario(
        capacity_report_supported=True,
        capacity_available_in=[AD3],
        attempts=[ScenarioAttempt(availability_domain=AD3, result="success")],
    )
    provisioner, gateway = make_provisioner(scenario, use_capacity_report=True)
    outcome = provisioner.run(single_round=True)

    assert outcome.succeeded
    assert gateway.launch_calls[0].availability_domain == AD3


def test_missing_capacity_report_permission_is_only_a_warning(make_provisioner):
    scenario = base_scenario(
        capacity_report_supported=False,
        attempts=[ScenarioAttempt(availability_domain=AD1, result="success")],
    )
    provisioner, _ = make_provisioner(scenario, use_capacity_report=True)
    assert provisioner.run(single_round=True).succeeded


# ---------------------------------------------------------------------------
# Shutdown
# ---------------------------------------------------------------------------


def test_shutdown_signal_interrupts_the_run(make_provisioner):
    shutdown = ShutdownSignal()
    shutdown.request("received SIGINT")
    provisioner, gateway = make_provisioner(base_scenario(), shutdown=shutdown)
    with pytest.raises(ShutdownRequested):
        provisioner.run()
    assert gateway.launch_calls == []


def test_shutdown_wakes_a_sleeping_wait_immediately():
    shutdown = ShutdownSignal()
    timer = threading.Timer(0.05, shutdown.request, args=("received SIGTERM",))
    timer.start()
    try:
        assert shutdown.wait(30.0) is True
    finally:
        timer.cancel()
    assert shutdown.reason == "received SIGTERM"


def test_shutdown_keeps_the_first_reason():
    shutdown = ShutdownSignal()
    shutdown.request("received SIGINT")
    shutdown.request("received SIGTERM")
    assert shutdown.reason == "received SIGINT"


def test_interrupted_run_records_state(make_provisioner, state_store: StateStore, config):
    shutdown = ShutdownSignal()
    provisioner, gateway = make_provisioner(base_scenario(), shutdown=shutdown)

    original = gateway.launch_instance

    def stop_after_first(request):
        shutdown.request("received SIGINT")
        return original(request)

    gateway.launch_instance = stop_after_first
    with pytest.raises(ShutdownRequested):
        provisioner.run()

    from oci_capacity_provisioner.state import request_fingerprint

    state = state_store.load(request_fingerprint(config, gateway.scenario.image_id))
    assert state.terminal_reason == "interrupted"


# ---------------------------------------------------------------------------
# Throttling
# ---------------------------------------------------------------------------


def test_throttling_backs_off_and_retries_the_same_domain(make_provisioner, monkeypatch):
    monkeypatch.setattr("oci_capacity_provisioner.provisioner.transient_backoff", lambda _n: 0.0)
    scenario = base_scenario(
        attempts=[
            ScenarioAttempt(
                availability_domain=AD1,
                result="error",
                status=429,
                code="TooManyRequests",
                message="slow down",
            ),
            ScenarioAttempt(availability_domain=AD1, result="success"),
        ]
    )
    provisioner, gateway = make_provisioner(scenario)
    outcome = provisioner.run(single_round=True)

    assert outcome.succeeded
    assert [call.availability_domain for call in gateway.launch_calls] == [AD1, AD1]


def test_throttling_retries_are_bounded(make_provisioner, monkeypatch):
    monkeypatch.setattr("oci_capacity_provisioner.provisioner.transient_backoff", lambda _n: 0.0)
    scenario = base_scenario(
        attempts=[
            ScenarioAttempt(
                availability_domain=AD1,
                result="error",
                status=429,
                code="TooManyRequests",
                message="slow down",
            )
            for _ in range(20)
        ]
    )
    provisioner, gateway = make_provisioner(scenario)
    provisioner.run(single_round=True)
    ad1_calls = [c for c in gateway.launch_calls if c.availability_domain == AD1]
    assert len(ad1_calls) <= 4


# ---------------------------------------------------------------------------
# The fake raises what production raises
# ---------------------------------------------------------------------------


def test_fake_capacity_error_classifies_as_capacity():
    from oci_capacity_provisioner.testing.fake_gateway import out_of_capacity_error

    assert classify_exception(out_of_capacity_error()).category is ErrorCategory.CAPACITY


# ---------------------------------------------------------------------------
# Audit regressions
# ---------------------------------------------------------------------------


def test_fatal_outcome_is_distinguishable_from_capacity_exhaustion(make_provisioner):
    """They must not share an exit code.

    The systemd unit in the docs sets `SuccessExitStatus=0 5 130`, so a fatal
    error reported as exit 5 would be seen by the supervisor as success — a
    permission or quota failure would be silently swallowed.
    """
    fatal = base_scenario(
        attempts=[
            ScenarioAttempt(
                availability_domain=AD1,
                result="error",
                status=403,
                code="NotAuthorized",
                message="denied",
            )
        ]
    )
    provisioner, _ = make_provisioner(fatal)
    outcome = provisioner.run()
    assert not outcome.succeeded
    assert outcome.fatal
    assert outcome.error_category == "PERMISSION"

    exhausted_provisioner, _ = make_provisioner(base_scenario())
    exhausted = exhausted_provisioner.run(single_round=True)
    assert not exhausted.succeeded
    assert not exhausted.fatal


def test_usage_is_measured_over_the_whole_region_not_the_configured_subset(
    make_provisioner, config_document: dict
):
    """Restricting availability_domains must not hide storage in the others.

    Boot volumes are listed per availability domain, so measuring only the
    configured subset would undercount the 200 GB ceiling.
    """
    config_document["retry"]["availability_domains"] = [AD1]
    config = build_config(config_document)
    seen: list[list[str]] = []

    scenario = base_scenario(attempts=[ScenarioAttempt(result="success")])
    provisioner, gateway = make_provisioner(scenario, config=config)
    original = gateway.list_volumes

    def spy(compartment_id, availability_domains):
        seen.append(list(availability_domains))
        return original(compartment_id, availability_domains)

    gateway.list_volumes = spy
    preflight = provisioner.preflight()

    assert preflight.availability_domains == [AD1], "launches must honour the subset"
    assert seen, "volumes were never listed"
    for domains in seen:
        assert set(domains) == {AD1, AD2, AD3}, "usage must sweep every domain in the region"


def test_repeated_token_rejection_cannot_loop_forever(make_provisioner):
    """An unbounded rotate-and-retry would be exactly the hammering this avoids."""
    scenario = base_scenario(
        attempts=[
            ScenarioAttempt(
                availability_domain=ad,
                result="error",
                status=409,
                code="InvalidatedRetryToken",
                message="The provided retry token was used in an earlier request.",
            )
            for ad in (AD1, AD1, AD1, AD2, AD2, AD2, AD3, AD3, AD3)
        ]
    )
    provisioner, gateway = make_provisioner(scenario)
    outcome = provisioner.run(single_round=True)

    assert not outcome.succeeded
    per_domain: dict[str, int] = {}
    for call in gateway.launch_calls:
        per_domain[call.availability_domain] = per_domain.get(call.availability_domain, 0) + 1
    assert per_domain, "no launches were attempted"
    for domain, count in per_domain.items():
        assert count <= 2, f"{domain} was retried {count} times after token rejection"


def test_rounds_rotate_starting_domain_when_capacity_report_ties(
    config_document: dict, state_store, monkeypatch
):
    """All-unavailable capacity reports must not freeze AD rotation on AD-1."""
    config_document["retry"]["max_runtime_hours"] = 0.25
    config = build_config(config_document)
    scenario = base_scenario(
        capacity_report_supported=True,
        capacity_available_in=[],
        attempts=[],
    )
    gateway = FakeOciGateway(scenario)
    shutdown = ShutdownSignal()
    provisioner = Provisioner(
        config=config,
        gateway=gateway,
        state_store=state_store,
        shutdown=shutdown,
        use_capacity_report=True,
    )

    waits = 0

    def fast_wait(self_signal: ShutdownSignal, _seconds: float) -> bool:
        nonlocal waits
        waits += 1
        if waits >= 2:
            self_signal.request("stop after two rounds")
            return True
        return False

    monkeypatch.setattr(ShutdownSignal, "wait", fast_wait)
    monkeypatch.setattr(
        "oci_capacity_provisioner.retry_policy.RunDeadline.allows_wait", lambda *_: True
    )

    with pytest.raises(Exception) as exc_info:
        provisioner.run()
    assert exc_info.type.__name__ == "ShutdownRequested"

    domains = [call.availability_domain for call in gateway.launch_calls]
    assert domains == [AD1, AD2, AD3, AD2, AD3, AD1]
