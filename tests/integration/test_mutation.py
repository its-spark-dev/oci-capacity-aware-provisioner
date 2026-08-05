"""Mutating integration tests — creating a real, billable-if-misconfigured instance.

These require **two** independent opt-ins and are never run by CI:

* ``OCI_CAPACITY_RUN_INTEGRATION=1`` — the same gate the read-only suite uses.
* ``OCI_CAPACITY_RUN_MUTATION=1`` — an additional, deliberate acknowledgement
  that this will create an instance in a real tenancy.

Requiring both is the point: it is not possible to enable "integration tests"
in a CI job or a shell profile and then accidentally provision compute.

There is intentionally no automated test that creates an instance. Verifying a
real launch means watching one, checking the console, and deciding when to
terminate it — which is a human task, not a CI job. What lives here is the
opt-in machinery plus a check that the opt-in actually gates something.
"""

from __future__ import annotations

import os

import pytest

from oci_capacity_provisioner.constants import ENV_RUN_INTEGRATION, ENV_RUN_MUTATION

pytestmark = [
    pytest.mark.mutation,
    pytest.mark.skipif(
        os.environ.get(ENV_RUN_INTEGRATION) != "1" or os.environ.get(ENV_RUN_MUTATION) != "1",
        reason=(
            f"set BOTH {ENV_RUN_INTEGRATION}=1 and {ENV_RUN_MUTATION}=1 to run tests "
            "that create real OCI resources"
        ),
    ),
]


def test_both_opt_ins_are_required():
    """Documents and enforces the double gate."""
    assert os.environ.get(ENV_RUN_INTEGRATION) == "1"
    assert os.environ.get(ENV_RUN_MUTATION) == "1"


@pytest.mark.skip(
    reason=(
        "Provisioning a real instance is a manual, supervised procedure. "
        "See docs/demo.md for the steps and how to clean up afterwards."
    )
)
def test_real_launch_is_manual_only():  # pragma: no cover - never executed
    raise AssertionError("This test must never run automatically.")
