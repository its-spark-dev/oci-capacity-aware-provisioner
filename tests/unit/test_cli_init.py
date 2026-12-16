"""Interactive ``init``: discovery, prompting, and what never gets written."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

from oci_capacity_provisioner import cli
from oci_capacity_provisioner.cli import app
from oci_capacity_provisioner.constants import ENV_FAKE_SCENARIO
from oci_capacity_provisioner.testing import FakeOciGateway, Scenario
from tests.conftest import AD1, AD2, AD3, EXAMPLE_COMPARTMENT, EXAMPLE_SUBNET

runner = CliRunner()


@pytest.fixture
def fake_gateway_env(tmp_path: Path, monkeypatch) -> Path:
    """Make `init` discover resources through the fake gateway."""
    scenario_path = tmp_path / "scenario.json"
    scenario = Scenario(
        compartment_id=EXAMPLE_COMPARTMENT,
        subnet_id=EXAMPLE_SUBNET,
        availability_domains=[AD1, AD2, AD3],
    )
    scenario_path.write_text(json.dumps(scenario.to_dict()), encoding="utf-8")
    monkeypatch.setenv(ENV_FAKE_SCENARIO, str(scenario_path))
    # `init` builds its gateway directly rather than through the simulation
    # seam, because it must work before any config exists.
    monkeypatch.setattr(
        cli, "build_gateway", lambda **_kwargs: FakeOciGateway(Scenario(**scenario.to_dict()))
    )
    return scenario_path


def answers(monkeypatch, *values: str) -> list[str]:
    """Feed scripted answers to ``typer.prompt`` and record what was asked."""
    queue = list(values)
    asked: list[str] = []

    def fake_prompt(text: str, default=None, type=None, **_kwargs):
        asked.append(text)
        if queue:
            raw = queue.pop(0)
            if raw == "":
                return default
            return type(raw) if type else raw
        return default

    monkeypatch.setattr(typer, "prompt", fake_prompt)
    return asked


def test_interactive_init_discovers_and_writes(
    tmp_path, fake_gateway_env, ssh_key_path, monkeypatch
):
    target = tmp_path / "config.toml"
    asked = answers(
        monkeypatch,
        "DEFAULT",  # profile
        "us-ashburn-1",  # region
        "2",  # compartment: the second entry
        "1",  # subnet: the first entry
        "my-instance",  # display name
        str(ssh_key_path),  # ssh key
        "2",  # ocpus
        "12",  # memory
        "50",  # boot volume
    )
    result = runner.invoke(app, ["init", "--config", str(target)])

    assert result.exit_code == 0, result.output
    assert target.is_file()
    contents = target.read_text(encoding="utf-8")
    assert 'display_name = "my-instance"' in contents
    assert EXAMPLE_COMPARTMENT in contents
    assert EXAMPLE_SUBNET in contents
    assert any("compartment" in question.lower() for question in asked)
    assert any("subnet" in question.lower() for question in asked)


def test_interactive_init_accepts_a_pasted_ocid(
    tmp_path, fake_gateway_env, ssh_key_path, monkeypatch
):
    target = tmp_path / "config.toml"
    pasted = "ocid1.compartment.oc1..aaaaaaaapastedbyhand"
    answers(
        monkeypatch,
        "DEFAULT",
        "us-ashburn-1",
        pasted,
        "1",
        "my-instance",
        str(ssh_key_path),
        "2",
        "12",
        "50",
    )
    result = runner.invoke(app, ["init", "--config", str(target)])
    assert result.exit_code == 0, result.output
    assert pasted in target.read_text(encoding="utf-8")


def test_init_lists_subnets_with_their_public_ip_status(
    tmp_path, fake_gateway_env, ssh_key_path, monkeypatch
):
    answers(
        monkeypatch,
        "DEFAULT",
        "us-ashburn-1",
        "1",
        "1",
        "my-instance",
        str(ssh_key_path),
        "2",
        "12",
        "50",
    )
    result = runner.invoke(app, ["init", "--config", str(tmp_path / "config.toml")])
    assert "public IPs allowed" in result.output


def test_init_reports_the_discovered_image(tmp_path, fake_gateway_env, ssh_key_path, monkeypatch):
    answers(
        monkeypatch,
        "DEFAULT",
        "us-ashburn-1",
        "1",
        "1",
        "my-instance",
        str(ssh_key_path),
        "2",
        "12",
        "50",
    )
    result = runner.invoke(app, ["init", "--config", str(tmp_path / "config.toml")])
    assert "compatible Arm image" in result.output
    assert "image_id is left empty" in result.output


def test_init_falls_back_to_manual_entry_when_the_profile_is_unusable(
    tmp_path, ssh_key_path, monkeypatch
):
    """A first-time user often runs `init` before their credentials work."""
    from oci_capacity_provisioner.errors import ConfigError

    def unusable(**_kwargs):
        raise ConfigError("OCI config file not found at ~/.oci/config.")

    monkeypatch.setattr(cli, "build_gateway", unusable)
    answers(
        monkeypatch,
        "DEFAULT",
        "us-ashburn-1",
        EXAMPLE_COMPARTMENT,
        EXAMPLE_SUBNET,
        "my-instance",
        str(ssh_key_path),
        "2",
        "12",
        "50",
    )
    target = tmp_path / "config.toml"
    result = runner.invoke(app, ["init", "--config", str(target)])

    assert result.exit_code == 0, result.output
    assert "Falling back to manual entry" in result.output
    assert EXAMPLE_SUBNET in target.read_text(encoding="utf-8")


def test_init_survives_a_compartment_listing_failure(
    tmp_path, fake_gateway_env, ssh_key_path, monkeypatch
):
    gateway = FakeOciGateway(Scenario(compartment_id=EXAMPLE_COMPARTMENT, subnet_id=EXAMPLE_SUBNET))

    def boom(_tenancy_id, *, include_inaccessible=False):
        raise RuntimeError("NotAuthorized")

    gateway.list_compartments = boom  # type: ignore[method-assign]
    monkeypatch.setattr(cli, "build_gateway", lambda **_kwargs: gateway)
    answers(
        monkeypatch,
        "DEFAULT",
        "us-ashburn-1",
        EXAMPLE_COMPARTMENT,
        "1",
        "my-instance",
        str(ssh_key_path),
        "2",
        "12",
        "50",
    )
    result = runner.invoke(app, ["init", "--config", str(tmp_path / "config.toml")])
    assert result.exit_code == 0, result.output
    assert "Could not list compartments" in result.output


def test_init_survives_a_subnet_listing_failure(
    tmp_path, fake_gateway_env, ssh_key_path, monkeypatch
):
    gateway = FakeOciGateway(Scenario(compartment_id=EXAMPLE_COMPARTMENT, subnet_id=EXAMPLE_SUBNET))

    def boom(_compartment_id, vcn_id=None):
        raise RuntimeError("NotAuthorized")

    gateway.list_subnets = boom  # type: ignore[method-assign]
    monkeypatch.setattr(cli, "build_gateway", lambda **_kwargs: gateway)
    answers(
        monkeypatch,
        "DEFAULT",
        "us-ashburn-1",
        "1",
        EXAMPLE_SUBNET,
        "my-instance",
        str(ssh_key_path),
        "2",
        "12",
        "50",
    )
    result = runner.invoke(app, ["init", "--config", str(tmp_path / "config.toml")])
    assert result.exit_code == 0, result.output
    assert "Could not list subnets" in result.output


def test_init_declines_to_overwrite_when_the_user_says_no(
    tmp_path, config_document, fake_gateway_env, monkeypatch
):
    from oci_capacity_provisioner.config import build_config, write_config

    target = tmp_path / "config.toml"
    write_config(build_config(config_document), target)
    original = target.read_text(encoding="utf-8")
    monkeypatch.setattr(typer, "confirm", lambda *_a, **_k: False)

    result = runner.invoke(app, ["init", "--config", str(target)])
    assert result.exit_code == 0
    assert "Left the existing config untouched" in result.output
    assert target.read_text(encoding="utf-8") == original


def test_init_force_overwrites(
    tmp_path, config_document, fake_gateway_env, ssh_key_path, monkeypatch
):
    from oci_capacity_provisioner.config import build_config, write_config

    target = tmp_path / "config.toml"
    write_config(build_config(config_document), target)
    answers(
        monkeypatch,
        "DEFAULT",
        "us-ashburn-1",
        "1",
        "1",
        "renamed-instance",
        str(ssh_key_path),
        "2",
        "12",
        "50",
    )
    result = runner.invoke(app, ["init", "--config", str(target), "--force"])
    assert result.exit_code == 0, result.output
    assert 'display_name = "renamed-instance"' in target.read_text(encoding="utf-8")


def test_init_runs_validation_after_writing(tmp_path, fake_gateway_env, ssh_key_path, monkeypatch):
    answers(
        monkeypatch,
        "DEFAULT",
        "us-ashburn-1",
        "1",
        "1",
        "my-instance",
        str(ssh_key_path),
        "2",
        "12",
        "50",
    )
    result = runner.invoke(app, ["init", "--config", str(tmp_path / "config.toml")])
    assert "Static validation" in result.output
    assert "Validating the new configuration" in result.output


def test_init_rebuilds_gateway_when_region_changes(tmp_path, ssh_key_path, monkeypatch):
    """Changing the region prompt must query subnets/images in the new region."""
    calls: list[str | None] = []
    phoenix_subnet = "ocid1.subnet.oc1.phx.aaaaaaaaphoenixsubnet"
    ashburn_subnet = "ocid1.subnet.oc1.iad.aaaaaaaaashburnsubnet"

    def build_for_region(*, profile: str = "DEFAULT", region: str | None = None, **_kwargs):
        calls.append(region)
        active_region = region or "us-phoenix-1"
        subnet = ashburn_subnet if active_region == "us-ashburn-1" else phoenix_subnet
        return FakeOciGateway(
            Scenario(
                region=active_region,
                home_region="us-ashburn-1",
                compartment_id=EXAMPLE_COMPARTMENT,
                subnet_id=subnet,
            )
        )

    monkeypatch.setattr(cli, "build_gateway", build_for_region)
    answers(
        monkeypatch,
        "DEFAULT",
        "us-ashburn-1",  # user overrides the profile's us-phoenix-1 default
        "1",
        "1",
        "my-instance",
        str(ssh_key_path),
        "2",
        "12",
        "50",
    )
    target = tmp_path / "config.toml"
    result = runner.invoke(app, ["init", "--config", str(target)])

    assert result.exit_code == 0, result.output
    assert calls == [None, "us-ashburn-1"]
    contents = target.read_text(encoding="utf-8")
    assert 'region = "us-ashburn-1"' in contents
    assert ashburn_subnet in contents
    assert phoenix_subnet not in contents
