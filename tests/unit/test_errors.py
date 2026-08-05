"""Error classification is the safety-critical decision in this project.

A fatal error misread as retryable turns the tool into the hammering loop it
exists to avoid; a capacity shortage misread as fatal makes it useless. These
tests pin both directions, using real ``oci.exceptions.ServiceError`` instances
so the classifier is exercised against the objects it will actually see.
"""

from __future__ import annotations

import socket

import pytest
from oci.exceptions import ServiceError

from oci_capacity_provisioner.errors import (
    ConfigError,
    ErrorCategory,
    classify_exception,
    describe_category,
)


def service_error(
    status: int, code: str, message: str = "", request_id: str = "req-1234567890"
) -> ServiceError:
    return ServiceError(status, code, {"opc-request-id": request_id}, message)


# ---------------------------------------------------------------------------
# Capacity
# ---------------------------------------------------------------------------


def test_out_of_host_capacity_is_retryable():
    """The real shape of an Ampere capacity shortage: 500 / InternalError."""
    classified = classify_exception(service_error(500, "InternalError", "Out of host capacity."))
    assert classified.category is ErrorCategory.CAPACITY
    assert classified.retryable is True
    assert classified.is_capacity


@pytest.mark.parametrize(
    "message",
    [
        "Out of host capacity.",
        "out of host capacity",
        "Out of capacity for this shape",
        "Insufficient host capacity in this availability domain",
        "No capacity available",
    ],
)
def test_capacity_message_variants(message: str):
    """Oracle documents the message only as 'similar to', so match loosely."""
    assert classify_exception(service_error(500, "InternalError", message)).is_capacity


def test_capacity_message_on_400_is_still_capacity():
    assert classify_exception(
        service_error(400, "InternalError", "Out of host capacity.")
    ).is_capacity


def test_generic_internal_error_is_transient_not_capacity():
    """A 500 that is not worded as capacity gets a short retry, not the long loop."""
    classified = classify_exception(service_error(500, "InternalError", "Something broke."))
    assert classified.category is ErrorCategory.TRANSIENT
    assert classified.retryable is True


def test_quota_worded_like_capacity_is_still_fatal():
    """'You may not have more' is not 'there is none right now'."""
    classified = classify_exception(
        service_error(400, "LimitExceeded", "Out of host capacity for standard-a1-core-count")
    )
    assert classified.category is ErrorCategory.QUOTA
    assert classified.retryable is False


# ---------------------------------------------------------------------------
# Fatal categories
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "code", "expected"),
    [
        (401, "NotAuthenticated", ErrorCategory.AUTH),
        (403, "NotAuthorized", ErrorCategory.PERMISSION),
        (403, "NotAllowed", ErrorCategory.PERMISSION),
        (404, "NotAuthorizedOrNotFound", ErrorCategory.PERMISSION),
        (404, "NotFound", ErrorCategory.NOT_FOUND),
        (400, "LimitExceeded", ErrorCategory.QUOTA),
        (400, "QuotaExceeded", ErrorCategory.QUOTA),
        (400, "InvalidParameter", ErrorCategory.INVALID_REQUEST),
        (400, "CannotParseRequest", ErrorCategory.INVALID_REQUEST),
        (409, "IncorrectState", ErrorCategory.CONFLICT),
        (409, "Conflict", ErrorCategory.CONFLICT),
        (405, "MethodNotAllowed", ErrorCategory.INVALID_REQUEST),
        (403, "SignUpRequired", ErrorCategory.BILLING),
        (400, "RelatedResourceNotAuthorizedOrNotFound", ErrorCategory.PERMISSION),
    ],
)
def test_fatal_codes_are_not_retryable(status: int, code: str, expected: ErrorCategory):
    classified = classify_exception(service_error(status, code, "boom"))
    assert classified.category is expected
    assert classified.retryable is False


def test_billing_message_wins_over_status():
    classified = classify_exception(
        service_error(400, "InvalidParameter", "Your account upgrade is in progress.")
    )
    assert classified.category is ErrorCategory.BILLING
    assert classified.retryable is False


def test_unknown_error_is_fatal_by_default():
    """Failing closed on the unrecognised case is the whole point."""
    classified = classify_exception(ValueError("something nobody anticipated"))
    assert classified.category is ErrorCategory.UNKNOWN
    assert classified.retryable is False


def test_unknown_service_code_with_ok_status_is_unknown():
    classified = classify_exception(service_error(418, "TeapotError", "I am a teapot"))
    assert classified.category is ErrorCategory.UNKNOWN
    assert classified.retryable is False


# ---------------------------------------------------------------------------
# Throttling and transport
# ---------------------------------------------------------------------------


def test_throttling_is_retryable():
    classified = classify_exception(service_error(429, "TooManyRequests", "Slow down"))
    assert classified.category is ErrorCategory.THROTTLE
    assert classified.retryable
    assert classified.is_transient


@pytest.mark.parametrize("status", [502, 503, 504])
def test_five_xx_is_transient(status: int):
    assert classify_exception(service_error(status, "ServiceUnavailable", "")).retryable


def test_timeout_needs_reconciliation():
    """A timed-out launch may have created an instance; reconcile before retrying."""
    classified = classify_exception(TimeoutError("read timed out"))
    assert classified.category is ErrorCategory.TIMEOUT
    assert classified.needs_reconciliation
    assert classified.retryable is False


def test_dns_failure_is_transient():
    classified = classify_exception(socket.gaierror("Name or service not known"))
    assert classified.category is ErrorCategory.TRANSIENT
    assert classified.retryable


def test_connection_reset_is_transient():
    assert classify_exception(ConnectionResetError("reset by peer")).retryable


# ---------------------------------------------------------------------------
# Idempotency tokens
# ---------------------------------------------------------------------------


def test_invalidated_retry_token_triggers_rotation_and_reconciliation():
    classified = classify_exception(
        service_error(409, "InvalidatedRetryToken", "The provided retry token was used earlier.")
    )
    assert classified.category is ErrorCategory.RETRY_TOKEN_INVALID
    assert classified.needs_token_rotation
    assert classified.needs_reconciliation
    assert classified.retryable is False


# ---------------------------------------------------------------------------
# Local configuration failures
# ---------------------------------------------------------------------------


def test_sdk_config_exceptions_map_to_config():
    from oci.exceptions import ConfigFileNotFound, InvalidPrivateKey, ProfileNotFound

    for exc in (
        ConfigFileNotFound("missing"),
        ProfileNotFound("nope"),
        InvalidPrivateKey("bad key"),
    ):
        classified = classify_exception(exc)
        assert classified.category is ErrorCategory.CONFIG
        assert classified.retryable is False


def test_own_config_error_maps_to_config():
    assert classify_exception(ConfigError("bad")).category is ErrorCategory.CONFIG


# ---------------------------------------------------------------------------
# Log-safe rendering
# ---------------------------------------------------------------------------


def test_log_fields_mask_the_request_id():
    classified = classify_exception(
        service_error(500, "InternalError", "Out of host capacity.", request_id="ABCDEFGH12345678")
    )
    fields = classified.as_log_fields()
    assert fields["request_id"] == "ABCDEFGH...5678"
    assert fields["oci_error_code"] == "InternalError"
    assert fields["retryable"] is True


def test_log_fields_redact_ocids_in_messages():
    classified = classify_exception(
        service_error(404, "NotFound", "Subnet ocid1.subnet.oc1.iad.aaaaaaaasecretvalue not found")
    )
    assert "aaaaaaaasecretvalue" not in classified.as_log_fields()["error_message"]


def test_service_error_with_no_message_does_not_crash():
    """The SDK leaves .message as None when it is not supplied."""
    classified = classify_exception(ServiceError(500, "InternalError", {}, None))
    assert classified.category in {ErrorCategory.TRANSIENT, ErrorCategory.CAPACITY}


def test_every_category_has_an_explanation():
    for category in ErrorCategory:
        assert describe_category(category)
