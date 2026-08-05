"""Structured logging.

There are two distinct output streams and they are deliberately not the same
thing:

* the **console**, which is prose for a human watching a run, handled by
  :mod:`oci_capacity_provisioner.ui`;
* the **JSONL audit trail**, which is what you grep at 3am to work out which
  availability domain was tried when and what OCI said, handled here.

Every field written to the audit trail passes through
:func:`oci_capacity_provisioner.redaction.redact_mapping` first.
"""

from __future__ import annotations

import contextlib
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

import structlog

from oci_capacity_provisioner.redaction import redact_mapping

_LOG_FILE_HANDLE: TextIO | None = None


def _utc_timestamper(_logger: Any, _method: str, event_dict: dict[str, Any]) -> dict[str, Any]:
    """Stamp every record with a UTC ISO-8601 timestamp."""
    event_dict["timestamp"] = datetime.now(UTC).isoformat(timespec="milliseconds")
    return event_dict


def _redactor(_logger: Any, _method: str, event_dict: dict[str, Any]) -> dict[str, Any]:
    """Apply central redaction to the whole record."""
    return redact_mapping(event_dict)


def _rename_event(_logger: Any, _method: str, event_dict: dict[str, Any]) -> dict[str, Any]:
    """Emit the message under ``event`` as ``event`` (already the structlog key)."""
    if "event" in event_dict and "level" not in event_dict:
        event_dict["level"] = "info"
    return event_dict


def configure_logging(
    *, level: str = "INFO", json_log_path: Path | None = None
) -> structlog.stdlib.BoundLogger:
    """Configure structlog and return the application logger.

    When ``json_log_path`` is ``None`` the audit trail is dropped entirely
    rather than written to stdout, which would interleave machine records into
    the human console output.
    """
    global _LOG_FILE_HANDLE  # noqa: PLW0603 - one process-wide handle by design

    close_previous = _LOG_FILE_HANDLE
    _LOG_FILE_HANDLE = None
    if close_previous is not None:
        with contextlib.suppress(OSError):
            close_previous.close()

    numeric_level = getattr(logging, level.upper(), logging.INFO)

    processors: list[Any] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        _utc_timestamper,
        _rename_event,
        structlog.processors.StackInfoRenderer(),
        _redactor,
        structlog.processors.JSONRenderer(sort_keys=True),
    ]

    if json_log_path is not None:
        json_log_path.parent.mkdir(parents=True, exist_ok=True)
        _LOG_FILE_HANDLE = json_log_path.open("a", encoding="utf-8")
        factory: Any = structlog.WriteLoggerFactory(file=_LOG_FILE_HANDLE)
    else:
        factory = structlog.ReturnLoggerFactory()

    structlog.configure(
        processors=processors,
        wrapper_class=structlog.make_filtering_bound_logger(numeric_level),
        logger_factory=factory,
        cache_logger_on_first_use=False,
    )
    return structlog.get_logger("oci_capacity_provisioner")  # type: ignore[no-any-return]


def get_logger() -> structlog.stdlib.BoundLogger:
    """Return the application logger, configuring a silent one if needed."""
    if not structlog.is_configured():
        configure_logging(json_log_path=None)
    return structlog.get_logger("oci_capacity_provisioner")  # type: ignore[no-any-return]


def shutdown_logging() -> None:
    """Flush and close the audit trail handle."""
    global _LOG_FILE_HANDLE  # noqa: PLW0603 - matches configure_logging
    handle = _LOG_FILE_HANDLE
    _LOG_FILE_HANDLE = None
    if handle is not None:
        try:
            handle.flush()
            handle.close()
        except OSError:  # pragma: no cover - closing a broken handle
            pass
