"""Optional generic JSON webhook.

Three rules shape this module:

* The URL comes from ``OCI_CAPACITY_WEBHOOK_URL`` and nowhere else. Webhook URLs
  are bearer credentials in practice, and config files get pasted into bug
  reports.
* Notifications fire on terminal events only — success, a fatal error, or
  running out of time. A message per capacity miss would be dozens of pings for
  an event the user already expects.
* A webhook failure never fails a provisioning run. The instance is the product;
  the notification is a courtesy.

The payload is a plain JSON document rather than a chat-service-specific format,
so it can be pointed at any receiver.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import httpx

from oci_capacity_provisioner.logging_setup import get_logger
from oci_capacity_provisioner.redaction import mask_ocid, mask_url


class NotificationEvent(StrEnum):
    """The terminal events worth telling someone about."""

    SUCCESS = "provision.success"
    FATAL = "provision.fatal"
    TIMEOUT = "provision.timeout"


@dataclass(frozen=True, slots=True)
class Notification:
    """A webhook payload before serialisation."""

    event: NotificationEvent
    title: str
    message: str
    details: dict[str, Any]

    def to_payload(self) -> dict[str, Any]:
        return {
            "source": "oci-capacity-aware-provisioner",
            "event": str(self.event),
            "title": self.title,
            "message": self.message,
            "details": self.details,
        }


class WebhookNotifier:
    """Posts terminal-event payloads to a generic JSON webhook."""

    def __init__(
        self,
        url: str | None,
        *,
        enabled: bool = False,
        timeout_seconds: float = 10.0,
        client: httpx.Client | None = None,
    ) -> None:
        self._url = url
        self._enabled = enabled and bool(url)
        self._timeout = timeout_seconds
        self._client = client

    @property
    def enabled(self) -> bool:
        return self._enabled

    def describe(self) -> str:
        """Return a log-safe description of where notifications go."""
        if not self._enabled:
            return "disabled"
        return mask_url(self._url)

    def send(self, notification: Notification) -> bool:
        """Post one notification. Returns whether it was delivered.

        Swallows every transport error on purpose: the caller has already got
        (or failed to get) an instance, and that outcome must not change because
        a webhook receiver is down.
        """
        if not self._enabled or not self._url:
            return False
        log = get_logger()
        payload = notification.to_payload()
        try:
            if self._client is not None:
                response = self._client.post(self._url, json=payload, timeout=self._timeout)
            else:
                response = httpx.post(self._url, json=payload, timeout=self._timeout)
            response.raise_for_status()
        except Exception as exc:  # noqa: BLE001 - notification must never be fatal
            log.warning(
                "webhook.failed",
                event_name=str(notification.event),
                webhook=self.describe(),
                reason=type(exc).__name__,
            )
            return False
        log.info("webhook.sent", event_name=str(notification.event), webhook=self.describe())
        return True


def success_notification(
    *,
    display_name: str,
    instance_id: str,
    availability_domain: str,
    public_ip: str | None,
    private_ip: str | None,
    region: str,
    attempts: int,
) -> Notification:
    return Notification(
        event=NotificationEvent.SUCCESS,
        title=f"Instance {display_name} is running",
        message=(
            f"Provisioned {display_name} in {availability_domain} after {attempts} attempt(s)."
        ),
        details={
            "display_name": display_name,
            "instance_id": mask_ocid(instance_id),
            "availability_domain": availability_domain,
            "region": region,
            "public_ip": public_ip,
            "private_ip": private_ip,
            "attempts": attempts,
        },
    )


def fatal_notification(
    *, display_name: str, reason: str, category: str, attempts: int
) -> Notification:
    return Notification(
        event=NotificationEvent.FATAL,
        title=f"Provisioning {display_name} stopped",
        message=reason,
        details={
            "display_name": display_name,
            "error_category": category,
            "attempts": attempts,
        },
    )


def timeout_notification(
    *, display_name: str, attempts: int, rounds: int, runtime_hours: float
) -> Notification:
    return Notification(
        event=NotificationEvent.TIMEOUT,
        title=f"Provisioning {display_name} ran out of time",
        message=(
            f"No Ampere A1 capacity became available within {runtime_hours:g}h "
            f"({rounds} round(s), {attempts} attempt(s))."
        ),
        details={
            "display_name": display_name,
            "attempts": attempts,
            "rounds": rounds,
            "max_runtime_hours": runtime_hours,
        },
    )
