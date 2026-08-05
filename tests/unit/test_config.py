"""Configuration loading, layering, and validation."""

from __future__ import annotations

from pathlib import Path

import pytest

from oci_capacity_provisioner.config import (
    CliOverrides,
    build_config,
    load_config,
    read_config_document,
    render_config_toml,
    resolve_config_path,
    write_config,
)
from oci_capacity_provisioner.constants import (
    DEFAULT_RETRY_INTERVAL_SECONDS,
    MIN_RETRY_INTERVAL_SECONDS,
)
from oci_capacity_provisioner.errors import ConfigError
from tests.conftest import EXAMPLE_COMPARTMENT, EXAMPLE_SUBNET

# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------


def test_defaults_are_sane_without_any_input():
    config = build_config({})
    assert config.instance.shape == "VM.Standard.A1.Flex"
    assert config.instance.ocpus == 2
    assert config.instance.memory_gb == 12
    assert config.instance.boot_volume_gb == 50
    assert config.retry.interval_seconds == DEFAULT_RETRY_INTERVAL_SECONDS
    assert config.image.image_id == ""


# ---------------------------------------------------------------------------
# Precedence: CLI > env > file > defaults
# ---------------------------------------------------------------------------


def test_environment_overrides_the_file(config_document: dict):
    config = build_config(config_document, environ={"OCI_REGION": "eu-frankfurt-1"})
    assert config.oci.region == "eu-frankfurt-1"


def test_cli_overrides_the_environment(config_document: dict):
    config = build_config(
        config_document,
        overrides=CliOverrides(region="ap-tokyo-1"),
        environ={"OCI_REGION": "eu-frankfurt-1"},
    )
    assert config.oci.region == "ap-tokyo-1"


def test_file_wins_over_defaults(config_document: dict):
    config = build_config(config_document, environ={})
    assert config.oci.region == "us-ashburn-1"


def test_empty_environment_variable_is_ignored(config_document: dict):
    config = build_config(config_document, environ={"OCI_REGION": ""})
    assert config.oci.region == "us-ashburn-1"


def test_all_documented_env_overrides_apply():
    config = build_config(
        {},
        environ={
            "OCI_PROFILE": "WORK",
            "OCI_REGION": "uk-london-1",
            "OCI_COMPARTMENT_ID": EXAMPLE_COMPARTMENT,
            "OCI_SUBNET_ID": EXAMPLE_SUBNET,
            "OCI_IMAGE_ID": "ocid1.image.oc1.iad.aaaaaaaaenvimage",
            "OCI_SSH_PUBLIC_KEY_PATH": "/tmp/env.pub",
        },
    )
    assert config.oci.profile == "WORK"
    assert config.oci.region == "uk-london-1"
    assert config.oci.compartment_id == EXAMPLE_COMPARTMENT
    assert config.oci.subnet_id == EXAMPLE_SUBNET
    assert config.image.image_id == "ocid1.image.oc1.iad.aaaaaaaaenvimage"
    assert config.instance.ssh_public_key_path == "/tmp/env.pub"


def test_webhook_url_comes_only_from_the_environment(config_document: dict):
    """The URL is a credential in practice, so it never lives in the config file."""
    url = "https://hooks.example.invalid/T000/B000/Xk9pQ2zR"
    config = build_config(config_document, environ={"OCI_CAPACITY_WEBHOOK_URL": url})
    assert config.webhook_url == url
    rendered = render_config_toml(config)
    assert url not in rendered
    assert "Xk9pQ2zR" not in rendered
    assert "hooks.example.invalid" not in rendered


def test_webhook_url_is_excluded_from_serialisation(config_document: dict):
    url = "https://hooks.example.invalid/T000/B000/Xk9pQ2zR"
    config = build_config(config_document, environ={"OCI_CAPACITY_WEBHOOK_URL": url})
    assert "webhook_url" not in config.model_dump()
    assert "Xk9pQ2zR" not in repr(config)


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def test_shape_allowlist_rejects_anything_else(config_document: dict):
    config_document["instance"]["shape"] = "VM.Standard.E4.Flex"
    with pytest.raises(ConfigError, match="not permitted"):
        build_config(config_document)


def test_interval_below_the_floor_is_rejected(config_document: dict):
    config_document["retry"]["interval_seconds"] = 60
    with pytest.raises(ConfigError, match=str(MIN_RETRY_INTERVAL_SECONDS)):
        build_config(config_document)


def test_interval_at_the_floor_is_accepted(config_document: dict):
    config_document["retry"]["interval_seconds"] = MIN_RETRY_INTERVAL_SECONDS
    assert build_config(config_document).retry.interval_seconds == MIN_RETRY_INTERVAL_SECONDS


def test_max_runtime_is_bounded(config_document: dict):
    config_document["retry"]["max_runtime_hours"] = 1000
    with pytest.raises(ConfigError, match="max_runtime_hours"):
        build_config(config_document)


def test_x86_architecture_is_rejected(config_document: dict):
    config_document["image"]["architecture"] = "x86_64"
    with pytest.raises(ConfigError, match="aarch64"):
        build_config(config_document)


def test_arm64_is_normalised_to_aarch64(config_document: dict):
    config_document["image"]["architecture"] = "ARM64"
    assert build_config(config_document).image.architecture == "aarch64"


def test_malformed_compartment_ocid_is_rejected(config_document: dict):
    config_document["oci"]["compartment_id"] = "not-an-ocid"
    with pytest.raises(ConfigError, match="compartment"):
        build_config(config_document)


def test_tenancy_ocid_is_accepted_as_the_root_compartment(config_document: dict):
    config_document["oci"]["compartment_id"] = "ocid1.tenancy.oc1..aaaaaaaaexample"
    assert build_config(config_document).oci.compartment_id.startswith("ocid1.tenancy.")


def test_malformed_subnet_ocid_is_rejected(config_document: dict):
    config_document["oci"]["subnet_id"] = "ocid1.vcn.oc1.iad.aaaaaaaawrongtype"
    with pytest.raises(ConfigError, match="subnet"):
        build_config(config_document)


def test_unknown_key_is_rejected_rather_than_silently_ignored(config_document: dict):
    config_document["instance"]["allow_paid_shapes"] = True
    with pytest.raises(ConfigError):
        build_config(config_document)


def test_duplicate_availability_domains_are_rejected(config_document: dict):
    config_document["retry"]["availability_domains"] = ["AD-1", "AD-1"]
    with pytest.raises(ConfigError, match="duplicates"):
        build_config(config_document)


def test_validation_error_names_the_offending_field(config_document: dict):
    config_document["instance"]["ocpus"] = 99
    with pytest.raises(ConfigError) as excinfo:
        build_config(config_document)
    assert "instance.ocpus" in excinfo.value.message


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------


def test_missing_explicit_config_path_is_an_error(tmp_path: Path):
    with pytest.raises(ConfigError, match="not found"):
        resolve_config_path(tmp_path / "nope.toml")


def test_missing_config_is_tolerated_when_not_required():
    config = load_config(None, require_file=False)
    assert config.source_path is None


def test_missing_config_is_an_error_when_required(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ConfigError, match="No config file found"):
        load_config(None, require_file=True)


def test_invalid_toml_reports_the_file(tmp_path: Path):
    path = tmp_path / "config.toml"
    path.write_text("[oci\nregion = ", encoding="utf-8")
    with pytest.raises(ConfigError, match="not valid TOML"):
        read_config_document(path)


def test_env_config_path_is_searched_first(tmp_path: Path, config_document: dict, monkeypatch):
    target = tmp_path / "custom.toml"
    write_config(build_config(config_document), target)
    monkeypatch.setenv("OCI_CAPACITY_CONFIG", str(target))
    assert resolve_config_path(None) == target


# ---------------------------------------------------------------------------
# Round-tripping
# ---------------------------------------------------------------------------


def test_rendered_config_round_trips(tmp_path: Path, config_document: dict):
    original = build_config(config_document)
    path = tmp_path / "config.toml"
    write_config(original, path)
    reloaded = build_config(read_config_document(path))
    assert reloaded.oci.region == original.oci.region
    assert reloaded.instance.display_name == original.instance.display_name
    assert reloaded.retry.interval_seconds == original.retry.interval_seconds
    assert reloaded.instance.assign_public_ip == original.instance.assign_public_ip


def test_written_config_is_owner_only(tmp_path: Path, config_document: dict):
    path = tmp_path / "config.toml"
    write_config(build_config(config_document), path)
    assert path.stat().st_mode & 0o077 == 0
