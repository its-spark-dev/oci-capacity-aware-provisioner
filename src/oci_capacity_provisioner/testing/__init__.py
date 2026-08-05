"""Test doubles shipped with the package.

These exist so that the simulated end-to-end suite can drive the *installed*
CLI as a subprocess — the same binary a user runs — without a tenancy, a
credential, or a network. Contributors can use them the same way.

Nothing here can weaken a guardrail: the fake replaces the OCI API, not the
policy layer, so every cost check, duplicate check, and pacing rule still runs.
"""

from oci_capacity_provisioner.testing.fake_gateway import (
    FakeOciGateway,
    Scenario,
    load_scenario,
)

__all__ = ["FakeOciGateway", "Scenario", "load_scenario"]
