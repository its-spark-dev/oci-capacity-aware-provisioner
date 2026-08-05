"""Redaction: nothing sensitive reaches a log, a webhook, or a state file."""

from __future__ import annotations

from oci_capacity_provisioner.redaction import (
    REDACTED,
    mask_ocid,
    mask_request_id,
    mask_url,
    redact_mapping,
    redact_text,
)

FULL_OCID = "ocid1.subnet.oc1.iad.aaaaaaaaverysecretsubnetvalue"
PRIVATE_KEY = (
    "-----BEGIN OPENSSH PRIVATE KEY-----\n"
    "b3BlbnNzaC1rZXktdjEAAAAA\n"
    "-----END OPENSSH PRIVATE KEY-----"
)


def test_ocid_keeps_both_ends_and_drops_the_middle():
    masked = mask_ocid(FULL_OCID)
    assert masked.startswith("ocid1.subnet.")
    assert masked.endswith(FULL_OCID[-6:])
    assert "verysecret" not in masked


def test_short_values_are_masked_entirely():
    assert mask_ocid("short") == REDACTED
    assert mask_ocid(None) == REDACTED


def test_empty_string_stays_empty():
    assert mask_ocid("") == ""


def test_request_id_is_masked():
    assert mask_request_id("ABCDEFGHIJKLMNOP") == "ABCDEFGH...MNOP"
    assert mask_request_id(None) == REDACTED
    assert mask_request_id("short") == REDACTED


def test_url_keeps_only_scheme_and_host():
    masked = mask_url("https://hooks.example.invalid/services/T000/B000/XXXXsecretXXXX")
    assert masked == f"https://hooks.example.invalid/{REDACTED}"
    assert "secret" not in masked


def test_non_url_is_fully_redacted():
    assert mask_url("not a url") == REDACTED


def test_private_keys_never_survive_redaction():
    assert "b3BlbnNzaC1rZXktdjEAAAAA" not in redact_text(f"key was {PRIVATE_KEY} oops")
    assert REDACTED in redact_text(PRIVATE_KEY)


def test_ocids_inside_free_text_are_masked():
    scrubbed = redact_text(f"Subnet {FULL_OCID} was not found")
    assert "verysecretsubnetvalue" not in scrubbed
    assert "ocid1.subnet." in scrubbed


def test_urls_inside_free_text_are_masked():
    assert "secret-path" not in redact_text("posting to https://host.invalid/secret-path now")


def test_secret_keys_are_dropped_by_name():
    payload = {
        "authorization": "Bearer abc123",
        "webhook_url": "https://host.invalid/hook/secret",
        "pass_phrase": "hunter2",
        "key_file": "/home/user/.oci/oci_api_key.pem",
        "fingerprint": "aa:bb:cc:dd",
        "auth_token": "t0ken",
    }
    redacted = redact_mapping(payload)
    assert all(value == REDACTED for value in redacted.values())


def test_idempotency_token_is_not_treated_as_a_secret():
    """It is a correlation identifier the user needs to see in logs."""
    assert (
        redact_mapping({"idempotency_token": "ocap-abc123"})["idempotency_token"] == "ocap-abc123"
    )


def test_id_keys_are_masked_rather_than_dropped():
    redacted = redact_mapping({"subnet_id": FULL_OCID, "instance_id": FULL_OCID})
    assert redacted["subnet_id"].startswith("ocid1.subnet.")
    assert "verysecret" not in redacted["subnet_id"]


def test_nested_structures_are_redacted():
    payload = {
        "outer": {"inner": {"compartment_id": FULL_OCID, "authorization": "Bearer x"}},
        "list": [{"subnet_id": FULL_OCID}, "plain text"],
    }
    redacted = redact_mapping(payload)
    assert "verysecret" not in str(redacted)
    assert redacted["outer"]["inner"]["authorization"] == REDACTED


def test_non_string_values_pass_through():
    redacted = redact_mapping({"attempts": 3, "retryable": True, "delay": 1.5, "nothing": None})
    assert redacted == {"attempts": 3, "retryable": True, "delay": 1.5, "nothing": None}


def test_masking_is_idempotent():
    """Values pass through several redaction layers on their way to a log line.

    Masking an already-masked OCID a second time used to shorten it below the
    length threshold and collapse it to [REDACTED], throwing away the
    correlation identifier the masking exists to preserve.
    """
    once = mask_ocid(FULL_OCID)
    assert mask_ocid(once) == once
    assert mask_ocid(mask_ocid(once)) == once


def test_redact_mapping_preserves_a_pre_masked_id():
    masked = mask_ocid(FULL_OCID)
    assert redact_mapping({"compartment_id": masked})["compartment_id"] == masked


def test_redacted_placeholder_survives_a_second_pass():
    assert mask_ocid(REDACTED) == REDACTED
