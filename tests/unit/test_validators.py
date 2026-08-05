"""SSH key validation and static configuration checks."""

from __future__ import annotations

import base64
from pathlib import Path

import pytest

from oci_capacity_provisioner.config import build_config
from oci_capacity_provisioner.models import CheckStatus
from oci_capacity_provisioner.validators import (
    SshKeyError,
    has_failures,
    read_ssh_public_key,
    validate_ssh_public_key_text,
    validate_static,
)
from tests.conftest import make_ssh_public_key


def status_of(results, name: str) -> CheckStatus:
    return next(result.status for result in results if result.name == name)


# ---------------------------------------------------------------------------
# SSH public keys
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("key_type", ["ssh-ed25519", "ssh-rsa", "ecdsa-sha2-nistp256"])
def test_valid_keys_are_accepted(key_type: str):
    key = make_ssh_public_key(key_type)
    assert validate_ssh_public_key_text(key).startswith(key_type)


def test_private_key_is_caught_with_a_specific_message(tmp_path: Path):
    """The single most common misconfiguration deserves its own error."""
    path = tmp_path / "id_ed25519"
    path.write_text(
        "-----BEGIN OPENSSH PRIVATE KEY-----\nQUJD\n-----END OPENSSH PRIVATE KEY-----\n",
        encoding="utf-8",
    )
    with pytest.raises(SshKeyError, match="PRIVATE key"):
        read_ssh_public_key(path)


def test_missing_file_explains_how_to_make_one(tmp_path: Path):
    with pytest.raises(SshKeyError, match="not found") as excinfo:
        read_ssh_public_key(tmp_path / "absent.pub")
    assert excinfo.value.remedy is not None
    assert "ssh-keygen" in excinfo.value.remedy


def test_directory_is_rejected(tmp_path: Path):
    with pytest.raises(SshKeyError, match="directory"):
        read_ssh_public_key(tmp_path)


def test_empty_file_is_rejected(tmp_path: Path):
    path = tmp_path / "empty.pub"
    path.write_text("\n\n", encoding="utf-8")
    with pytest.raises(SshKeyError, match="empty"):
        read_ssh_public_key(path)


def test_multiple_keys_are_rejected(tmp_path: Path):
    path = tmp_path / "many.pub"
    path.write_text(make_ssh_public_key() + "\n" + make_ssh_public_key() + "\n", encoding="utf-8")
    with pytest.raises(SshKeyError, match="2 keys"):
        read_ssh_public_key(path)


def test_unsupported_key_type_is_rejected():
    with pytest.raises(SshKeyError, match="Unsupported"):
        validate_ssh_public_key_text("ssh-dss AAAAB3NzaC1kc3M= user@host")


def test_malformed_single_token_is_rejected():
    with pytest.raises(SshKeyError, match="malformed"):
        validate_ssh_public_key_text("ssh-ed25519")


def test_non_base64_blob_is_rejected():
    with pytest.raises(SshKeyError, match="base64"):
        validate_ssh_public_key_text("ssh-ed25519 !!!not-base64!!! user@host")


def test_blob_that_disagrees_with_the_declared_type_is_rejected():
    """Catches an edited or corrupted .pub file rather than trusting the prefix."""
    mismatched = base64.b64encode((7).to_bytes(4, "big") + b"ssh-rsa" + b"\x00" * 16).decode()
    with pytest.raises(SshKeyError, match="inconsistent"):
        validate_ssh_public_key_text(f"ssh-ed25519 {mismatched} user@host")


def test_truncated_blob_is_rejected():
    with pytest.raises(SshKeyError, match="truncated"):
        validate_ssh_public_key_text(f"ssh-ed25519 {base64.b64encode(b'ab').decode()} u@h")


def test_comment_is_optional():
    key_type = "ssh-ed25519"
    key = make_ssh_public_key(key_type).rsplit(" ", 1)[0]
    assert validate_ssh_public_key_text(key)


# ---------------------------------------------------------------------------
# Static configuration checks
# ---------------------------------------------------------------------------


def test_complete_config_passes_static_validation(config):
    results = validate_static(config)
    assert not has_failures(results)
    assert status_of(results, "instance.ssh_public_key") is CheckStatus.PASS
    assert status_of(results, "instance.shape") is CheckStatus.PASS


def test_missing_region_fails(config_document: dict):
    config_document["oci"]["region"] = ""
    results = validate_static(build_config(config_document))
    assert status_of(results, "oci.region") is CheckStatus.FAIL
    assert has_failures(results)


def test_missing_subnet_fails(config_document: dict):
    config_document["oci"]["subnet_id"] = ""
    results = validate_static(build_config(config_document))
    assert status_of(results, "oci.subnet_id") is CheckStatus.FAIL


def test_bad_ssh_key_path_fails(config_document: dict):
    config_document["instance"]["ssh_public_key_path"] = "/nonexistent/key.pub"
    results = validate_static(build_config(config_document))
    assert status_of(results, "instance.ssh_public_key") is CheckStatus.FAIL


def test_pinned_image_warns_about_portability(config_document: dict):
    config_document["image"]["image_id"] = "ocid1.image.oc1.iad.aaaaaaaapinned"
    results = validate_static(build_config(config_document))
    assert status_of(results, "image.image_id") is CheckStatus.WARN


def test_disabled_public_ip_warns_about_reachability(config_document: dict):
    config_document["instance"]["assign_public_ip"] = False
    results = validate_static(build_config(config_document))
    assert status_of(results, "instance.assign_public_ip") is CheckStatus.WARN


def test_notifications_without_a_url_warns(config_document: dict):
    config_document["notification"]["enabled"] = True
    results = validate_static(build_config(config_document, environ={}))
    assert status_of(results, "notification.webhook") is CheckStatus.WARN


def test_notifications_with_a_url_passes(config_document: dict):
    config_document["notification"]["enabled"] = True
    config = build_config(
        config_document, environ={"OCI_CAPACITY_WEBHOOK_URL": "https://example.invalid/hook"}
    )
    assert status_of(validate_static(config), "notification.webhook") is CheckStatus.PASS


def test_every_failure_carries_a_remedy(config_document: dict):
    config_document["oci"]["region"] = ""
    config_document["oci"]["subnet_id"] = ""
    config_document["instance"]["ssh_public_key_path"] = "/nonexistent/key.pub"
    for result in validate_static(build_config(config_document)):
        if result.status is CheckStatus.FAIL:
            assert result.remedy, f"{result.name} has no remedy"
