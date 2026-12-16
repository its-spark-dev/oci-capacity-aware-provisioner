"""Run state, schema handling, and idempotency-token derivation."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from oci_capacity_provisioner.config import build_config
from oci_capacity_provisioner.constants import STATE_SCHEMA_VERSION
from oci_capacity_provisioner.state import (
    TOKEN_MAX_AGE_SECONDS,
    RunState,
    StateStore,
    build_idempotency_token,
    initialise_state,
    launch_request_from,
    request_fingerprint,
)
from tests.conftest import AD1, AD2, AD3

# ---------------------------------------------------------------------------
# Fingerprints
# ---------------------------------------------------------------------------


def test_identical_configs_share_a_fingerprint(config_document: dict):
    a = request_fingerprint(build_config(config_document), "img-1")
    b = request_fingerprint(build_config(config_document), "img-1")
    assert a == b


def test_changing_the_instance_changes_the_fingerprint(config_document: dict):
    base = request_fingerprint(build_config(config_document), "img-1")
    for section, key, value in [
        ("instance", "display_name", "other"),
        ("instance", "ocpus", 1),
        ("instance", "memory_gb", 6),
        ("instance", "boot_volume_gb", 60),
        ("instance", "assign_public_ip", False),
        ("oci", "region", "eu-frankfurt-1"),
    ]:
        mutated = {k: dict(v) for k, v in config_document.items()}
        mutated[section][key] = value
        assert request_fingerprint(build_config(mutated), "img-1") != base, (section, key)


def test_changing_the_image_changes_the_fingerprint(config_document: dict):
    config = build_config(config_document)
    assert request_fingerprint(config, "img-1") != request_fingerprint(config, "img-2")


# ---------------------------------------------------------------------------
# Idempotency tokens
# ---------------------------------------------------------------------------


def test_token_is_stable_for_the_same_request_and_domain():
    """This is what makes a timed-out launch safe to repeat verbatim."""
    assert build_idempotency_token("fp", AD1, 0) == build_idempotency_token("fp", AD1, 0)


def test_token_differs_per_availability_domain():
    """Reusing one token across domains earns an InvalidatedRetryToken."""
    assert build_idempotency_token("fp", AD1, 0) != build_idempotency_token("fp", AD2, 0)


def test_token_changes_when_the_epoch_is_bumped():
    assert build_idempotency_token("fp", AD1, 0) != build_idempotency_token("fp", AD1, 1)


def test_token_fits_within_the_oci_header_limit():
    token = build_idempotency_token("f" * 64, AD1, 7)
    assert len(token) <= 64
    assert token.startswith("ocap-")


def test_token_epoch_is_not_bumped_by_a_failed_attempt():
    state = RunState(fingerprint="fp")
    state.ensure_token_epoch()
    first = state.token_for(AD1)
    state.record_attempt(AD1, error_category="CAPACITY")
    state.record_attempt(AD1, error_category="CAPACITY")
    assert state.token_for(AD1) == first


def test_expired_token_rotates_automatically():
    state = RunState(fingerprint="fp")
    state.ensure_token_epoch()
    first = state.token_for(AD1)
    assert state.token_issued_at is not None
    stale = datetime.fromisoformat(state.token_issued_at) + timedelta(
        seconds=TOKEN_MAX_AGE_SECONDS + 1
    )
    state.ensure_token_epoch(now=stale)
    assert state.token_for(AD1) != first
    assert state.token_epoch == 2


def test_token_without_an_issue_time_is_treated_as_expired():
    assert RunState(fingerprint="fp").token_expired()


def test_corrupt_issue_time_is_treated_as_expired():
    state = RunState(fingerprint="fp", token_issued_at="not-a-timestamp")
    assert state.token_expired()


def test_explicit_rotation_bumps_the_epoch():
    state = RunState(fingerprint="fp")
    state.rotate_token()
    assert state.token_epoch == 1


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def test_state_round_trips(state_store: StateStore):
    state = RunState(fingerprint="abc123", display_name="demo", attempts=4)
    state_store.save(state)
    assert state_store.load("abc123").attempts == 4


def test_missing_state_returns_a_fresh_record(state_store: StateStore):
    assert state_store.load("never-seen").attempts == 0


def test_corrupt_state_file_is_discarded_not_fatal(state_store: StateStore):
    """The Compute API is the source of truth; a broken file must not stop a run."""
    path = state_store.path_for("abc123")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    assert state_store.load("abc123").attempts == 0


def test_state_from_a_different_schema_is_discarded(state_store: StateStore):
    path = state_store.path_for("abc123")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema_version": 9999, "attempts": 77}), encoding="utf-8")
    assert state_store.load("abc123").attempts == 0


def test_unknown_keys_from_a_newer_version_are_ignored():
    payload = {"schema_version": STATE_SCHEMA_VERSION, "attempts": 3, "future_field": "x"}
    assert RunState.from_dict(payload).attempts == 3


def test_state_file_is_owner_only(state_store: StateStore):
    path = state_store.save(RunState(fingerprint="abc123"))
    assert path.stat().st_mode & 0o077 == 0


def test_state_never_persists_a_secret(state_store: StateStore, config):
    state = initialise_state(state_store, config, "ocid1.image.oc1.iad.fake")
    state.record_attempt(AD1, request_id="SENSITIVEREQUESTID12345")
    payload = json.dumps(state_store.save(state).read_text())
    for forbidden in ("BEGIN", "PRIVATE KEY", "webhook", "http://", "https://"):
        assert forbidden not in payload
    assert "SENSITIVEREQUESTID12345" not in payload


def test_recorded_request_id_is_masked():
    state = RunState(fingerprint="fp")
    state.record_attempt(AD1, request_id="ABCDEFGHIJKLMNOP")
    assert state.last_request_id == "ABCDEFGH...MNOP"


# ---------------------------------------------------------------------------
# Launch request assembly
# ---------------------------------------------------------------------------


def test_launch_request_carries_the_state_token(config, state_store: StateStore):
    state = initialise_state(state_store, config, "ocid1.image.oc1.iad.fake")
    request = launch_request_from(
        config,
        availability_domain=AD1,
        image_id="ocid1.image.oc1.iad.fake",
        ssh_authorized_keys="ssh-ed25519 AAAA test",
        state=state,
    )
    assert request.idempotency_token == state.token_for(AD1)
    assert request.availability_domain == AD1
    assert request.shape == config.instance.shape


def test_redacted_summary_masks_every_ocid(config, state_store: StateStore):
    state = initialise_state(state_store, config, "ocid1.image.oc1.iad.fakeimagevalue")
    request = launch_request_from(
        config,
        availability_domain=AD1,
        image_id="ocid1.image.oc1.iad.fakeimagevalue",
        ssh_authorized_keys="ssh-ed25519 AAAA test",
        state=state,
    )
    summary = request.redacted_summary()
    assert "..." in summary["compartment_id"]
    assert "..." in summary["subnet_id"]
    assert "ssh_authorized_keys" not in summary


def test_initialise_state_resets_per_run_counters(config, state_store: StateStore):
    first = initialise_state(state_store, config, "img")
    first.rounds = 5
    first.record_terminal("capacity_exhausted")
    state_store.save(first)

    second = initialise_state(state_store, config, "img")
    assert second.rounds == 0
    assert second.terminal_reason is None
    assert second.attempts == first.attempts  # attempts accumulate across runs


def test_utc_timestamps_are_timezone_aware():
    state = RunState(fingerprint="fp")
    state.record_attempt(AD1)
    assert state.last_attempt_at is not None
    assert state.updated_at is not None
    assert datetime.fromisoformat(state.last_attempt_at).tzinfo is not None
    assert datetime.fromisoformat(state.updated_at).utcoffset() == UTC.utcoffset(None)


def test_find_latest_returns_most_recent_matching_run(
    config_document: dict, state_store: StateStore, monkeypatch
):
    from oci_capacity_provisioner import state as state_module

    tick = 0
    base = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)

    def next_moment() -> datetime:
        nonlocal tick
        tick += 1
        return base + timedelta(seconds=tick)

    monkeypatch.setattr(state_module, "utc_now", next_moment)

    first_cfg = build_config(config_document)
    older = initialise_state(state_store, first_cfg, "ocid1.image.oc1.iad.aaaaaaaaolder")
    older.record_attempt(AD1)
    older.record_terminal("capacity_exhausted")
    state_store.save(older)

    newer = initialise_state(state_store, first_cfg, "ocid1.image.oc1.iad.aaaaaaaanewer")
    newer.record_attempt(AD2)
    newer.record_attempt(AD3)
    newer.record_terminal("succeeded")
    state_store.save(newer)

    other_doc = {
        **config_document,
        "instance": {**config_document["instance"], "display_name": "other-instance"},
    }
    other = initialise_state(
        state_store, build_config(other_doc), "ocid1.image.oc1.iad.aaaaaaaaother"
    )
    other.record_attempt(AD1)
    state_store.save(other)

    # Corrupt file in runs/ must be ignored safely.
    (state_store.directory / "runs" / "corrupt.json").write_text("{not json", encoding="utf-8")

    found = state_store.find_latest(
        display_name=first_cfg.instance.display_name,
        region=first_cfg.oci.region,
        compartment_id=first_cfg.oci.compartment_id,
    )
    assert found is not None
    assert found.resolved_image_id == "ocid1.image.oc1.iad.aaaaaaaanewer"
    assert found.attempts == 2
    assert found.terminal_reason == "succeeded"
