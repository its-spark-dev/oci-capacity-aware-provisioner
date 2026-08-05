"""OCI Capacity-Aware Provisioner.

A safety-first, capacity-aware OCI compute provisioner that handles temporary
host-capacity shortages with bounded retries, idempotency, cost guardrails, and
duplicate-instance prevention.
"""

from __future__ import annotations

from importlib import metadata

DISTRIBUTION_NAME = "oci-capacity-aware-provisioner"


def _resolve_version() -> str:
    """Return the installed distribution version.

    The distribution metadata is the single source of truth for the version;
    ``pyproject.toml`` is the only place the number is written down.
    """
    try:
        return metadata.version(DISTRIBUTION_NAME)
    except metadata.PackageNotFoundError:  # pragma: no cover - source tree without install
        return "0.0.0+unknown"


__version__ = _resolve_version()

__all__ = ["DISTRIBUTION_NAME", "__version__"]
