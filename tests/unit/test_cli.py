"""CLI behaviour: exit codes, output, and the guarantee of no stray tracebacks."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from oci_capacity_provisioner import __version__
from oci_capacity_provisioner.cli import app
from oci_capacity_provisioner.config import build_config, write_config
from oci_capacity_provisioner.constants import ENV_FAKE_SCENARIO, ExitCode
from oci_capacity_provisioner.testing import Scenario
from oci_capacity_provisioner.testing.fake_gateway import ScenarioAttempt
from tests.conftest import AD1, AD2, AD3, EXAMPLE_COMPARTMENT, EXAMPLE_SUBNET

runner = CliRunner()


@pytest.fixture
def config_file(tmp_path: Path, config_document: dict) -> Path:
    path = tmp_path / "config.toml"
    write_config(build_config(config_document), path)
    return path


@pytest.fixture
def scenario_file(tmp_path: Path, monkeypatch) -> Path:
    path = tmp_path / "scenario.json"
    scenario = Scenario(
        compartment_id=EXAMPLE_COMPARTMENT,
        subnet_id=EXAMPLE_SUBNET,
        availability_domains=[AD1, AD2, AD3],
        capacity_report_supported=False,
        attempts=[
            ScenarioAttempt(availability_domain=AD1, result="capacity"),
            ScenarioAttempt(availability_domain=AD2, result="capacity"),
            ScenarioAttempt(availability_domain=AD3, result="success"),
        ],
    )
    path.write_text(json.dumps(scenario.to_dict(), indent=2), encoding="utf-8")
    monkeypatch.setenv(ENV_FAKE_SCENARIO, str(path))
    return path


def invoke(*args: str):
    return runner.invoke(app, list(args))


# ---------------------------------------------------------------------------
# version / help
# ---------------------------------------------------------------------------


def test_version_prints_the_package_version():
    result = invoke("version")
    assert result.exit_code == 0
    assert __version__ in result.output


def test_help_lists_every_command():
    result = invoke("--help")
    assert result.exit_code == 0
    for command in ("init", "validate-config", "doctor", "launch", "status", "version"):
        assert command in result.output


def test_no_arguments_shows_help():
    assert invoke().exit_code != 0


# ---------------------------------------------------------------------------
# validate-config
# ---------------------------------------------------------------------------


def test_validate_config_passes_on_a_good_file(config_file: Path):
    result = invoke("validate-config", "--config", str(config_file))
    assert result.exit_code == 0
    assert "FAIL" not in result.output
    assert "validate-config: " in result.output


def test_validate_config_fails_with_a_precheck_code(tmp_path: Path, config_document: dict):
    config_document["oci"]["region"] = ""
    path = tmp_path / "config.toml"
    write_config(build_config(config_document), path)
    result = invoke("validate-config", "--config", str(path))
    assert result.exit_code == int(ExitCode.PRECHECK_FAILED)
    assert "FAIL" in result.output


def test_missing_config_file_exits_with_a_config_code(tmp_path: Path):
    result = invoke("validate-config", "--config", str(tmp_path / "absent.toml"))
    assert result.exit_code == int(ExitCode.CONFIG_ERROR)
    assert "Traceback" not in result.output


def test_validate_config_online_uses_the_gateway(config_file: Path, scenario_file: Path):
    result = invoke("validate-config", "--config", str(config_file), "--online")
    assert result.exit_code == 0
    assert "oci.authentication" in result.output


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------


def test_doctor_offline_runs_without_credentials(config_file: Path):
    result = invoke("doctor", "--config", str(config_file), "--offline")
    assert result.exit_code == 0
    assert "python.version" in result.output


def test_doctor_online_reports_every_check(config_file: Path, scenario_file: Path):
    result = invoke("doctor", "--config", str(config_file))
    assert result.exit_code == 0
    for check in ("oci.authentication", "network.subnet", "compute.shape", "allowance.a1_ocpus"):
        assert check in result.output


def test_doctor_fails_on_a_private_subnet(config_file: Path, scenario_file: Path):
    scenario = json.loads(scenario_file.read_text())
    scenario["subnet_prohibits_public_ip"] = True
    scenario_file.write_text(json.dumps(scenario), encoding="utf-8")
    result = invoke("doctor", "--config", str(config_file))
    assert result.exit_code == int(ExitCode.PRECHECK_FAILED)


# ---------------------------------------------------------------------------
# launch --dry-run
# ---------------------------------------------------------------------------


def test_dry_run_sends_nothing_and_shows_the_request(config_file: Path, scenario_file: Path):
    result = invoke("launch", "--config", str(config_file), "--dry-run")
    assert result.exit_code == 0
    assert "No LaunchInstance request was sent" in result.output
    assert "VM.Standard.A1.Flex" in result.output
    assert "idempotency_token" in result.output
    # Nothing was created, so the scenario is unchanged.
    assert json.loads(scenario_file.read_text())["instances"] == []


def test_dry_run_masks_identifiers(config_file: Path, scenario_file: Path):
    result = invoke("launch", "--config", str(config_file), "--dry-run")
    assert EXAMPLE_SUBNET not in result.output
    assert EXAMPLE_COMPARTMENT not in result.output
    assert "ocid1.subnet" in result.output


def test_dry_run_shows_the_availability_domain_order(config_file: Path, scenario_file: Path):
    result = invoke("launch", "--config", str(config_file), "--dry-run")
    assert AD1 in result.output
    assert "->" in result.output


def test_dry_run_shows_the_allowance_projection(config_file: Path, scenario_file: Path):
    result = invoke("launch", "--config", str(config_file), "--dry-run")
    assert "A1 OCPUs" in result.output


# ---------------------------------------------------------------------------
# launch
# ---------------------------------------------------------------------------


def test_launch_once_succeeds_on_the_third_domain(config_file: Path, scenario_file: Path):
    result = invoke("launch", "--config", str(config_file), "--once")
    assert result.exit_code == 0
    assert "Instance ready" in result.output
    assert "203.0.113.42" in result.output
    assert "ssh ubuntu@203.0.113.42" in result.output


def test_second_run_detects_the_existing_instance(config_file: Path, scenario_file: Path):
    """Re-running must be a safe no-op, including through the doctor gate.

    The instance created by the first run consumes the whole allowance, so a
    naive projection would refuse the second run. It must not: no launch
    request is going to be sent.
    """
    assert invoke("launch", "--config", str(config_file), "--once").exit_code == 0
    result = invoke("launch", "--config", str(config_file), "--once")
    assert result.exit_code == 0
    assert "already exists" in result.output
    # Exactly one instance exists; nothing was created the second time.
    assert len(json.loads(scenario_file.read_text())["instances"]) == 1


def test_launch_returns_capacity_exhausted_when_nothing_is_free(
    config_file: Path, scenario_file: Path
):
    scenario = json.loads(scenario_file.read_text())
    scenario["attempts"] = []
    scenario_file.write_text(json.dumps(scenario), encoding="utf-8")
    result = invoke("launch", "--config", str(config_file), "--once")
    assert result.exit_code == int(ExitCode.CAPACITY_EXHAUSTED)


def test_launch_refuses_when_doctor_fails(config_file: Path, scenario_file: Path):
    scenario = json.loads(scenario_file.read_text())
    scenario["subnet_prohibits_public_ip"] = True
    scenario_file.write_text(json.dumps(scenario), encoding="utf-8")
    result = invoke("launch", "--config", str(config_file), "--once")
    assert result.exit_code == int(ExitCode.PRECHECK_FAILED)
    assert "Refusing to launch" in result.output


def test_launch_blocked_by_the_allowance_guardrail(config_file: Path, scenario_file: Path):
    scenario = json.loads(scenario_file.read_text())
    scenario["instances"] = [
        {
            "id": "ocid1.instance.oc1.iad.aaaaaaaaother",
            "display_name": "someone-elses",
            "lifecycle_state": "RUNNING",
            "availability_domain": AD1,
            "shape": "VM.Standard.A1.Flex",
            "ocpus": 2,
            "memory_in_gbs": 12,
        }
    ]
    scenario_file.write_text(json.dumps(scenario), encoding="utf-8")
    result = invoke("launch", "--config", str(config_file), "--once")
    assert result.exit_code == int(ExitCode.PRECHECK_FAILED)


def test_cli_flag_overrides_the_config_file(config_file: Path, scenario_file: Path):
    result = invoke(
        "launch", "--config", str(config_file), "--dry-run", "--display-name", "flag-wins"
    )
    assert "flag-wins" in result.output


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


def test_status_reports_no_instance(config_file: Path, scenario_file: Path):
    result = invoke("status", "--config", str(config_file))
    assert result.exit_code == 0
    assert "No live instance" in result.output


def test_status_reports_a_running_instance(config_file: Path, scenario_file: Path):
    invoke("launch", "--config", str(config_file), "--once")
    result = invoke("status", "--config", str(config_file))
    assert result.exit_code == 0
    assert "RUNNING" in result.output
    assert "VM.Standard.A1.Flex" in result.output
    assert "203.0.113.42" in result.output
    assert "Local run record (not authoritative)" in result.output
    assert "attempts: 3" in result.output


def test_status_reports_local_record_even_when_no_live_instance(
    config_file: Path, scenario_file: Path
):
    scenario = json.loads(scenario_file.read_text())
    scenario["attempts"] = []
    scenario_file.write_text(json.dumps(scenario), encoding="utf-8")

    assert invoke("launch", "--config", str(config_file), "--once").exit_code == int(
        ExitCode.CAPACITY_EXHAUSTED
    )
    result = invoke("status", "--config", str(config_file))
    assert result.exit_code == 0
    assert "No live instance" in result.output
    assert "Local run record (not authoritative)" in result.output
    assert "capacity_exhausted" in result.output


def test_status_masks_the_instance_ocid(config_file: Path, scenario_file: Path):
    invoke("launch", "--config", str(config_file), "--once")
    result = invoke("status", "--config", str(config_file))
    assert "..." in result.output


# ---------------------------------------------------------------------------
# init
# ---------------------------------------------------------------------------


def test_init_non_interactive_writes_a_config(tmp_path: Path, ssh_key_path: Path):
    target = tmp_path / "generated.toml"
    result = invoke(
        "init",
        "--config",
        str(target),
        "--non-interactive",
        "--region",
        "us-ashburn-1",
        "--compartment-id",
        EXAMPLE_COMPARTMENT,
        "--subnet-id",
        EXAMPLE_SUBNET,
        "--ssh-public-key-path",
        str(ssh_key_path),
    )
    assert result.exit_code == 0, result.output
    assert target.is_file()
    assert 'shape = "VM.Standard.A1.Flex"' in target.read_text()


def test_init_non_interactive_requires_the_essentials(tmp_path: Path):
    result = invoke("init", "--config", str(tmp_path / "x.toml"), "--non-interactive")
    assert result.exit_code != 0
    assert "Missing required value" in result.output


def test_init_refuses_to_clobber_without_force(config_file: Path):
    result = invoke("init", "--config", str(config_file), "--non-interactive")
    assert result.exit_code != 0
    assert "already exists" in result.output


def test_init_never_writes_a_secret(tmp_path: Path, ssh_key_path: Path, monkeypatch):
    monkeypatch.setenv("OCI_CAPACITY_WEBHOOK_URL", "https://hooks.example.invalid/Xk9pQ2zR")
    target = tmp_path / "generated.toml"
    invoke(
        "init",
        "--config",
        str(target),
        "--non-interactive",
        "--region",
        "us-ashburn-1",
        "--compartment-id",
        EXAMPLE_COMPARTMENT,
        "--subnet-id",
        EXAMPLE_SUBNET,
        "--ssh-public-key-path",
        str(ssh_key_path),
    )
    assert "Xk9pQ2zR" not in target.read_text()


# ---------------------------------------------------------------------------
# Error presentation
# ---------------------------------------------------------------------------


def test_expected_errors_never_show_a_traceback(tmp_path: Path):
    result = invoke("launch", "--config", str(tmp_path / "absent.toml"))
    assert "Traceback" not in result.output
    assert "Error:" in result.output
    assert "Fix:" in result.output


def test_debug_flag_is_accepted(tmp_path: Path):
    result = invoke("--debug", "launch", "--config", str(tmp_path / "absent.toml"))
    assert result.exit_code == int(ExitCode.CONFIG_ERROR)


def test_simulation_mode_announces_itself(config_file: Path, scenario_file: Path):
    result = invoke("status", "--config", str(config_file))
    assert "Simulation mode" in result.output


def test_version_output_is_machine_readable():
    """`VERSION=$(oci-capacity-provisioner version)` must yield exactly the version.

    Rich's automatic highlighter used to colour the number by inserting ANSI
    inside the token, so the captured string was not '0.1.0' and the release
    workflow's version check failed. Colour is forced on in the test environment,
    so this asserts the real, escaped output.
    """
    result = invoke("version")
    assert result.exit_code == 0
    assert result.output.strip() == __version__
    assert "\x1b" not in result.output, "version output must carry no ANSI escapes"


def test_the_ssh_command_is_plain_and_unwrapped(config_file: Path, scenario_file: Path):
    """It is the one line users copy; escapes or a line break would break it."""
    invoke("launch", "--config", str(config_file), "--once")
    result = invoke("status", "--config", str(config_file))
    ssh_lines = [
        line for line in result.output.splitlines() if line.strip().startswith("ssh ubuntu@")
    ]
    assert ssh_lines, "no ssh command was printed"
    assert "\x1b" not in ssh_lines[0]
    assert ssh_lines[0].strip() == "ssh ubuntu@203.0.113.42"
