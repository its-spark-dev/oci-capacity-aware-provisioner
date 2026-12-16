"""Durable run state and idempotency-token derivation.

State exists for one reason: a launch that times out may still have created an
instance. Local state alone is never trusted to answer that — the Compute API
is — but state records *what to ask about*: which display name, which token,
which availability domain was in flight.

Nothing secret is persisted. The file holds OCIDs (identifiers, not
credentials), a derived token, and timing. No key material, no webhook URL, no
copy of the config.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from oci_capacity_provisioner.constants import STATE_SCHEMA_VERSION, default_state_dir
from oci_capacity_provisioner.models import LaunchRequest, ProvisionerConfig
from oci_capacity_provisioner.redaction import mask_request_id

# OCI accepts up to 64 characters for opc-retry-token. Staying well under that
# keeps room for the prefix and avoids any server-side truncation surprises.
_TOKEN_LENGTH: Final = 40
_TOKEN_PREFIX: Final = "ocap-"  # noqa: S105 - a token *prefix*, not a secret

# Oracle expires a retry token after 24 hours. Rotating at 20 hours means a
# long run never presents a token the service has already forgotten.
TOKEN_MAX_AGE_SECONDS: Final = 20 * 3600


def utc_now() -> datetime:
    return datetime.now(UTC)


def _iso(moment: datetime | None) -> str | None:
    return moment.isoformat() if moment else None


def request_fingerprint(config: ProvisionerConfig, image_id: str) -> str:
    """Stable hash of everything that makes a launch request *this* request.

    Two runs with the same fingerprint are the same logical request, so they may
    share an idempotency token; anything that changes the resulting instance
    changes the fingerprint and therefore the token.
    """
    parts = [
        config.oci.region,
        config.oci.compartment_id,
        config.oci.subnet_id,
        config.instance.display_name,
        config.instance.shape,
        str(config.instance.ocpus),
        str(config.instance.memory_gb),
        str(config.instance.boot_volume_gb),
        str(config.instance.assign_public_ip),
        image_id,
    ]
    digest = hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()
    return digest


def build_idempotency_token(fingerprint: str, availability_domain: str, epoch: int) -> str:
    """Derive the ``opc-retry-token`` for one (request, AD, epoch) triple.

    The availability domain is part of the input because OCI invalidates a retry
    token when it is presented with a materially different request body; reusing
    one token across domains would earn an ``InvalidatedRetryToken``.

    ``epoch`` is bumped only when the token must be abandoned — it expired, or
    the service rejected it. It is never bumped merely because an attempt
    failed, which is what makes a timed-out launch safe to repeat verbatim.
    """
    material = f"{fingerprint}|{availability_domain}|{epoch}"
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()
    return f"{_TOKEN_PREFIX}{digest[: _TOKEN_LENGTH - len(_TOKEN_PREFIX)]}"


@dataclass(slots=True)
class RunState:
    """Everything worth remembering between attempts and between runs."""

    schema_version: int = STATE_SCHEMA_VERSION
    fingerprint: str = ""
    display_name: str = ""
    region: str = ""
    compartment_id: str = ""
    resolved_image_id: str = ""
    pid: int = field(default_factory=os.getpid)
    hostname: str = ""
    started_at: str | None = None
    updated_at: str | None = None
    last_attempt_at: str | None = None
    last_availability_domain: str | None = None
    last_error_category: str | None = None
    last_request_id: str | None = None
    token_epoch: int = 0
    token_issued_at: str | None = None
    attempts: int = 0
    rounds: int = 0
    instance_id: str | None = None
    terminal_reason: str | None = None

    # -- serialisation ----------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> RunState:
        """Rebuild state, tolerating unknown or missing keys.

        Forward compatibility matters here: a state file written by a newer
        version must not crash an older one, and a file from an incompatible
        schema is discarded rather than misread.
        """
        version = payload.get("schema_version")
        if version != STATE_SCHEMA_VERSION:
            return cls()
        known = set(cls.__dataclass_fields__)
        return cls(**{key: value for key, value in payload.items() if key in known})

    # -- token management -------------------------------------------------

    def token_expired(self, now: datetime | None = None) -> bool:
        if not self.token_issued_at:
            return True
        try:
            issued = datetime.fromisoformat(self.token_issued_at)
        except (ValueError, TypeError):
            return True
        if issued.tzinfo is None:
            # A hand-edited or foreign-written state file can carry a naive
            # timestamp; subtracting it from an aware one raises TypeError.
            # Assume UTC rather than crashing a run over a bookkeeping field.
            issued = issued.replace(tzinfo=UTC)
        moment = now or utc_now()
        try:
            return (moment - issued).total_seconds() >= TOKEN_MAX_AGE_SECONDS
        except (TypeError, OverflowError):
            return True

    def rotate_token(self, now: datetime | None = None) -> None:
        """Abandon the current token generation and start a new one."""
        self.token_epoch += 1
        self.token_issued_at = _iso(now or utc_now())

    def ensure_token_epoch(self, now: datetime | None = None) -> None:
        """Refresh the token generation if it has aged out."""
        if self.token_expired(now):
            self.rotate_token(now)

    def token_for(self, availability_domain: str) -> str:
        return build_idempotency_token(self.fingerprint, availability_domain, self.token_epoch)

    # -- bookkeeping ------------------------------------------------------

    def record_attempt(
        self,
        availability_domain: str,
        *,
        error_category: str | None = None,
        request_id: str | None = None,
        now: datetime | None = None,
    ) -> None:
        moment = now or utc_now()
        self.attempts += 1
        self.last_attempt_at = _iso(moment)
        self.last_availability_domain = availability_domain
        self.last_error_category = error_category
        self.last_request_id = mask_request_id(request_id) if request_id else None
        self.updated_at = _iso(moment)

    def record_success(self, instance_id: str, now: datetime | None = None) -> None:
        moment = now or utc_now()
        self.instance_id = instance_id
        self.terminal_reason = "succeeded"
        self.updated_at = _iso(moment)

    def record_terminal(self, reason: str, now: datetime | None = None) -> None:
        self.terminal_reason = reason
        self.updated_at = _iso(now or utc_now())


class StateStore:
    """Reads and writes :class:`RunState` atomically.

    One file per logical request, so two different display names on the same
    machine keep independent histories.
    """

    def __init__(self, directory: Path | None = None) -> None:
        self.directory = directory or default_state_dir()

    def path_for(self, fingerprint: str) -> Path:
        return self.directory / "runs" / f"{fingerprint[:16]}.json"

    def load(self, fingerprint: str) -> RunState:
        path = self.path_for(fingerprint)
        if not path.is_file():
            return RunState(fingerprint=fingerprint)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            # A corrupt state file is not worth failing a run over: the Compute
            # API is the source of truth for whether an instance exists.
            return RunState(fingerprint=fingerprint)
        state = RunState.from_dict(payload)
        state.fingerprint = fingerprint
        return state

    def save(self, state: RunState) -> Path:
        """Write state via a temporary file and an atomic rename."""
        path = self.path_for(state.fingerprint)
        path.parent.mkdir(parents=True, exist_ok=True)
        state.updated_at = _iso(utc_now())
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(
            json.dumps(state.to_dict(), indent=2, sort_keys=True), encoding="utf-8"
        )
        temporary.chmod(0o600)
        temporary.replace(path)
        return path

    def clear(self, fingerprint: str) -> None:
        self.path_for(fingerprint).unlink(missing_ok=True)

    def find_latest(
        self,
        *,
        display_name: str,
        region: str,
        compartment_id: str,
    ) -> RunState | None:
        """Return the most recent local record matching the instance identity.

        Used by ``status`` when ``image.image_id`` is unset (the recommended
        setup), so the resolved image OCID is not stored in ``config.toml``.
        """
        runs_dir = self.directory / "runs"
        if not runs_dir.is_dir():
            return None
        matches: list[RunState] = []
        for path in runs_dir.glob("*.json"):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(payload, dict):
                continue
            state = RunState.from_dict(payload)
            if not state.fingerprint:
                continue
            if (
                state.display_name == display_name
                and (not region or state.region == region)
                and state.compartment_id == compartment_id
                and (state.attempts > 0 or state.instance_id)
            ):
                matches.append(state)
        if not matches:
            return None
        return max(matches, key=lambda item: item.updated_at or item.started_at or "")


def initialise_state(
    store: StateStore,
    config: ProvisionerConfig,
    image_id: str,
    *,
    hostname: str = "",
) -> RunState:
    """Load or create the state for this logical request and stamp the run."""
    fingerprint = request_fingerprint(config, image_id)
    state = store.load(fingerprint)
    state.fingerprint = fingerprint
    state.display_name = config.instance.display_name
    state.region = config.oci.region
    state.compartment_id = config.oci.compartment_id
    state.resolved_image_id = image_id
    state.pid = os.getpid()
    state.hostname = hostname
    state.started_at = _iso(utc_now())
    state.terminal_reason = None
    state.rounds = 0
    state.ensure_token_epoch()
    return state


def launch_request_from(
    config: ProvisionerConfig,
    *,
    availability_domain: str,
    image_id: str,
    ssh_authorized_keys: str,
    state: RunState,
) -> LaunchRequest:
    """Assemble the exact request that will be sent for this attempt."""
    return LaunchRequest(
        display_name=config.instance.display_name,
        availability_domain=availability_domain,
        compartment_id=config.oci.compartment_id,
        subnet_id=config.oci.subnet_id,
        image_id=image_id,
        shape=config.instance.shape,
        ocpus=config.instance.ocpus,
        memory_gb=config.instance.memory_gb,
        boot_volume_gb=config.instance.boot_volume_gb,
        assign_public_ip=config.instance.assign_public_ip,
        ssh_authorized_keys=ssh_authorized_keys,
        idempotency_token=state.token_for(availability_domain),
    )
