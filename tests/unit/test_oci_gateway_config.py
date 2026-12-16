"""OCI SDK config and key-file error translation in ``OciSdkGateway``."""

from __future__ import annotations

from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from typer.testing import CliRunner

from oci_capacity_provisioner.cli import app
from oci_capacity_provisioner.config import build_config, write_config
from oci_capacity_provisioner.constants import ExitCode
from oci_capacity_provisioner.errors import ConfigError
from oci_capacity_provisioner.oci_gateway import OciSdkGateway


def _write_oci_profile(config_path: Path, key_path: Path) -> None:
    config_path.write_text(
        "\n".join(
            [
                "[DEFAULT]",
                "user=ocid1.user.oc1..aaaaaaaaexampleuser",
                "fingerprint=aa:bb:cc:dd:ee:ff:00:11:22:33:44:55:66:77:88:99",
                "tenancy=ocid1.tenancy.oc1..aaaaaaaaexampletenancy",
                "region=us-ashburn-1",
                f"key_file={key_path}",
                "",
            ]
        ),
        encoding="utf-8",
    )


def test_missing_key_file_raises_config_error(tmp_path: Path):
    oci_cfg = tmp_path / "oci_config"
    _write_oci_profile(oci_cfg, tmp_path / "does_not_exist.pem")

    with pytest.raises(ConfigError) as exc_info:
        OciSdkGateway(profile="DEFAULT", config_file=oci_cfg)

    assert "key_file" in exc_info.value.message
    assert exc_info.value.remedy


def test_invalid_private_key_raises_config_error(tmp_path: Path):
    key_path = tmp_path / "bad.pem"
    key_path.write_text("not a valid private key", encoding="utf-8")
    oci_cfg = tmp_path / "oci_config"
    _write_oci_profile(oci_cfg, key_path)

    with pytest.raises(ConfigError) as exc_info:
        OciSdkGateway(profile="DEFAULT", config_file=oci_cfg)

    assert "private key" in exc_info.value.message
    assert exc_info.value.remedy


def test_encrypted_key_without_passphrase_raises_config_error(tmp_path: Path):
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    encrypted_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.BestAvailableEncryption(b"test-passphrase"),
    )
    key_path = tmp_path / "encrypted.pem"
    key_path.write_bytes(encrypted_pem)

    oci_cfg = tmp_path / "oci_config"
    _write_oci_profile(oci_cfg, key_path)

    with pytest.raises(ConfigError) as exc_info:
        OciSdkGateway(profile="DEFAULT", config_file=oci_cfg)

    assert "passphrase" in exc_info.value.message.lower()
    assert exc_info.value.remedy


def test_malformed_oci_config_ini_raises_config_error(tmp_path: Path):
    oci_cfg = tmp_path / "oci_config"
    oci_cfg.write_text("user=without-section-header\n", encoding="utf-8")

    with pytest.raises(ConfigError) as exc_info:
        OciSdkGateway(profile="DEFAULT", config_file=oci_cfg)

    assert exc_info.value.remedy


def test_cli_doctor_reports_bad_oci_key_without_traceback(
    tmp_path: Path, config_document: dict, monkeypatch
):
    key_path = tmp_path / "bad.pem"
    key_path.write_text("invalid key bytes", encoding="utf-8")
    oci_cfg = tmp_path / "oci_config"
    _write_oci_profile(oci_cfg, key_path)
    monkeypatch.setenv("OCI_CONFIG_FILE", str(oci_cfg))

    app_cfg = tmp_path / "config.toml"
    write_config(build_config(config_document), app_cfg)

    result = CliRunner().invoke(app, ["doctor", "--config", str(app_cfg)])
    assert result.exit_code == int(ExitCode.CONFIG_ERROR)
    assert "Traceback" not in result.output
    assert "private key" in result.output
