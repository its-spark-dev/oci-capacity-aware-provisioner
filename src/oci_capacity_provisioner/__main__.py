"""Allow ``python -m oci_capacity_provisioner`` as an alternative entry point."""

from __future__ import annotations

from oci_capacity_provisioner.cli import main

if __name__ == "__main__":  # pragma: no cover - trivial dispatch
    raise SystemExit(main())
