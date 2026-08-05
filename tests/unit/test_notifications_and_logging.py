"""Webhook notifications and the JSONL audit trail."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from oci_capacity_provisioner.logging_setup import (
    configure_logging,
    get_logger,
    shutdown_logging,
)
from oci_capacity_provisioner.notifications import (
    NotificationEvent,
    WebhookNotifier,
    fatal_notification,
    success_notification,
    timeout_notification,
)
from oci_capacity_provisioner.redaction import REDACTED

WEBHOOK = "https://hooks.example.invalid/services/T000/B000/Xk9pQ2zR"


def transport_recording(requests: list[httpx.Request], status: int = 200) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status)

    return httpx.Client(transport=httpx.MockTransport(handler))


def sample_success():
    return success_notification(
        display_name="demo",
        instance_id="ocid1.instance.oc1.iad.aaaaaaaasecretinstanceid",
        availability_domain="Uocm:US-ASHBURN-AD-1",
        public_ip="203.0.113.10",
        private_ip="10.0.0.5",
        region="us-ashburn-1",
        attempts=3,
    )


# ---------------------------------------------------------------------------
# Delivery
# ---------------------------------------------------------------------------


def test_disabled_notifier_sends_nothing():
    requests: list[httpx.Request] = []
    notifier = WebhookNotifier(WEBHOOK, enabled=False, client=transport_recording(requests))
    assert notifier.send(sample_success()) is False
    assert requests == []


def test_enabled_without_a_url_sends_nothing():
    notifier = WebhookNotifier(None, enabled=True)
    assert not notifier.enabled
    assert notifier.send(sample_success()) is False


def test_successful_delivery():
    requests: list[httpx.Request] = []
    notifier = WebhookNotifier(WEBHOOK, enabled=True, client=transport_recording(requests))
    assert notifier.send(sample_success()) is True
    assert len(requests) == 1
    payload = json.loads(requests[0].content)
    assert payload["event"] == NotificationEvent.SUCCESS
    assert payload["source"] == "oci-capacity-aware-provisioner"


def test_webhook_failure_never_propagates():
    """The instance is the product; a downed receiver must not change the outcome."""
    requests: list[httpx.Request] = []
    notifier = WebhookNotifier(WEBHOOK, enabled=True, client=transport_recording(requests, 500))
    assert notifier.send(sample_success()) is False


def test_transport_error_never_propagates():
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    notifier = WebhookNotifier(WEBHOOK, enabled=True, client=client)
    assert notifier.send(sample_success()) is False


# ---------------------------------------------------------------------------
# Payload safety
# ---------------------------------------------------------------------------


def test_instance_ocid_is_masked_in_the_payload():
    payload = sample_success().to_payload()
    assert "aaaaaaaasecretinstanceid" not in json.dumps(payload)
    assert payload["details"]["instance_id"].startswith("ocid1.instan")


def test_public_ip_is_included_because_the_user_needs_it():
    assert sample_success().to_payload()["details"]["public_ip"] == "203.0.113.10"


def test_describe_masks_the_url():
    notifier = WebhookNotifier(WEBHOOK, enabled=True)
    described = notifier.describe()
    assert "Xk9pQ2zR" not in described
    assert described == f"https://hooks.example.invalid/{REDACTED}"


def test_disabled_notifier_describes_itself_as_disabled():
    assert WebhookNotifier(None, enabled=False).describe() == "disabled"


# ---------------------------------------------------------------------------
# Which events fire
# ---------------------------------------------------------------------------


def test_only_terminal_events_exist():
    """There is deliberately no per-attempt event: it would be dozens of pings."""
    assert {str(event) for event in NotificationEvent} == {
        "provision.success",
        "provision.fatal",
        "provision.timeout",
    }


def test_fatal_notification_carries_the_category():
    payload = fatal_notification(
        display_name="demo", reason="Permission denied", category="PERMISSION", attempts=1
    ).to_payload()
    assert payload["event"] == NotificationEvent.FATAL
    assert payload["details"]["error_category"] == "PERMISSION"


def test_timeout_notification_reports_the_budget():
    payload = timeout_notification(
        display_name="demo", attempts=42, rounds=14, runtime_hours=48
    ).to_payload()
    assert payload["event"] == NotificationEvent.TIMEOUT
    assert payload["details"]["max_runtime_hours"] == 48


# ---------------------------------------------------------------------------
# JSONL audit trail
# ---------------------------------------------------------------------------


@pytest.fixture
def log_file(tmp_path: Path):
    path = tmp_path / "logs" / "provisioner.jsonl"
    configure_logging(level="INFO", json_log_path=path)
    yield path
    shutdown_logging()


def read_records(path: Path) -> list[dict]:
    shutdown_logging()
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def test_records_are_json_lines_with_utc_timestamps(log_file: Path):
    get_logger().info("launch.attempt", round=1, availability_domain="Uocm:US-ASHBURN-AD-1")
    records = read_records(log_file)
    assert records[0]["event"] == "launch.attempt"
    assert records[0]["round"] == 1
    assert records[0]["timestamp"].endswith("+00:00")


def test_log_directory_is_created(tmp_path: Path):
    path = tmp_path / "deep" / "nested" / "provisioner.jsonl"
    configure_logging(level="INFO", json_log_path=path)
    get_logger().info("run.started")
    shutdown_logging()
    assert path.is_file()


def test_ocids_are_masked_in_the_audit_trail(log_file: Path):
    get_logger().info("launch.attempt", subnet_id="ocid1.subnet.oc1.iad.aaaaaaaaverysecretsubnet")
    assert "verysecretsubnet" not in log_file.read_text(encoding="utf-8")


def test_secrets_are_dropped_from_the_audit_trail(log_file: Path):
    get_logger().info("webhook.sent", authorization="Bearer topsecret", webhook=WEBHOOK)
    contents = log_file.read_text(encoding="utf-8")
    assert "topsecret" not in contents
    assert "Xk9pQ2zR" not in contents


def test_level_filtering_is_applied(tmp_path: Path):
    path = tmp_path / "provisioner.jsonl"
    configure_logging(level="WARNING", json_log_path=path)
    log = get_logger()
    log.info("should.not.appear")
    log.warning("should.appear")
    records = read_records(path)
    assert [record["event"] for record in records] == ["should.appear"]


def test_no_log_path_writes_nothing_to_stdout(capsys):
    configure_logging(level="INFO", json_log_path=None)
    get_logger().info("run.started", round=1)
    shutdown_logging()
    assert capsys.readouterr().out == ""
