"""Read-only integration tests against a real OCI tenancy.

These are **opt-in and never run in CI**. They require ``OCI_CAPACITY_RUN_INTEGRATION=1``
and a working ``~/.oci/config``, and they only ever *read*: list availability
domains, read the subnet, resolve an image, total current usage.

Nothing here creates, modifies, or destroys anything. Tests that would mutate a
tenancy live in ``test_mutation.py`` behind a second, separate opt-in.

Run them with::

    OCI_CAPACITY_RUN_INTEGRATION=1 pytest tests/integration -m integration
"""

from __future__ import annotations

import os

import pytest

from oci_capacity_provisioner.config import load_config
from oci_capacity_provisioner.constants import A1_FLEX_SHAPE, ENV_RUN_INTEGRATION
from oci_capacity_provisioner.doctor import run_doctor
from oci_capacity_provisioner.image_resolver import resolve_image
from oci_capacity_provisioner.models import CheckStatus
from oci_capacity_provisioner.oci_gateway import build_gateway
from oci_capacity_provisioner.usage import measure_usage

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get(ENV_RUN_INTEGRATION) != "1",
        reason=f"set {ENV_RUN_INTEGRATION}=1 to run read-only tests against a real tenancy",
    ),
]


@pytest.fixture(scope="module")
def real_config():
    try:
        return load_config(None, require_file=True)
    except Exception as exc:  # noqa: BLE001 - a missing config is a skip, not a failure
        pytest.skip(f"no usable config.toml: {exc}")


@pytest.fixture(scope="module")
def real_gateway(real_config):
    try:
        return build_gateway(profile=real_config.oci.profile, region=real_config.oci.region or None)
    except Exception as exc:  # noqa: BLE001 - a missing credential is a skip
        pytest.skip(f"no usable OCI profile: {exc}")


def test_authentication_works(real_gateway):
    assert real_gateway.get_tenancy_name()


def test_region_has_availability_domains(real_gateway, real_config):
    domains = real_gateway.list_availability_domains(real_config.oci.compartment_id)
    assert domains
    assert all(domain.name for domain in domains)


def test_subnet_is_readable(real_gateway, real_config):
    subnet = real_gateway.get_subnet(real_config.oci.subnet_id)
    assert subnet.id == real_config.oci.subnet_id
    assert subnet.vcn_id


def test_an_arm_ubuntu_image_resolves(real_gateway, real_config):
    image = resolve_image(
        real_gateway,
        real_config.image,
        compartment_id=real_config.oci.compartment_id,
        shape=A1_FLEX_SHAPE,
    )
    assert image.id.startswith("ocid1.image.")


def test_usage_is_measurable(real_gateway, real_config):
    """If this fails, every guardrail will correctly refuse to launch."""
    domains = [
        ad.name for ad in real_gateway.list_availability_domains(real_config.oci.compartment_id)
    ]
    snapshot = measure_usage(
        real_gateway,
        compartment_id=real_config.oci.compartment_id,
        availability_domains=domains,
    )
    assert snapshot.measured, snapshot.usage.unmeasured_reason


def test_doctor_reports_no_failures(real_gateway, real_config):
    report = run_doctor(real_config, real_gateway)
    failures = [f"{r.name}: {r.detail}" for r in report.results if r.status is CheckStatus.FAIL]
    assert not failures, failures


def test_this_module_contains_no_mutating_calls():
    """A guard against someone adding a mutating call to the read-only suite.

    Deliberately a source-text check: it fails at review time, before anyone
    discovers the problem by finding an unexpected instance in their tenancy.
    """
    import pathlib

    source = pathlib.Path(__file__).read_text(encoding="utf-8")
    # Everything above this test is the actual suite; the list below is data.
    suite = source.split("def test_this_module_contains_no_mutating_calls")[0]
    for forbidden in ("launch_instance", "terminate_instance", "create_", "delete_", "update_"):
        assert forbidden not in suite, f"read-only suite must not call {forbidden}"
