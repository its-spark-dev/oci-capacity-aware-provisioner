"""Centralised redaction of identifiers and secrets.

Every user-visible surface — console output, the JSONL log, webhook payloads,
and the state file — routes through this module. Keeping it in one place means
"does this leak?" is answered by reading a single file.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any, Final

REDACTED: Final = "[REDACTED]"

_OCID_RE: Final = re.compile(r"ocid1\.[a-z0-9_-]+\.[a-z0-9-]*\.[a-z0-9-]*\.?[a-zA-Z0-9._-]+")

_PRIVATE_KEY_RE: Final = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
    re.DOTALL,
)

_URL_RE: Final = re.compile(r"https?://[^\s\"'<>]+")

# Matches a value this module has already masked: a prefix, an ellipsis, and a
# short tail, with no whitespace.
_ALREADY_MASKED_RE: Final = re.compile(r"^\S*\.\.\.\S*$")

# Keys whose values are never safe to print, regardless of nesting depth.
_SECRET_KEY_SUBSTRINGS: Final[tuple[str, ...]] = (
    "authorization",
    "auth_token",
    "webhook",
    "password",
    "passphrase",
    "pass_phrase",
    "private_key",
    "key_file",
    "secret",
    "token",
    "fingerprint",
    "credential",
)

# Keys that hold an OCID and should be masked rather than dropped, so the user
# can still correlate log lines without the full identifier appearing on disk.
_OCID_KEY_SUFFIXES: Final[tuple[str, ...]] = ("_id", "_ocid", "id", "ocid")

_SAFE_TOKEN_KEYS: Final[tuple[str, ...]] = ("idempotency_token", "retry_token", "opc_retry_token")


def mask_ocid(value: str | None, *, keep_head: int = 14, keep_tail: int = 6) -> str:
    """Mask an OCID, keeping enough of both ends to stay recognisable.

    ``ocid1.subnet.oc1.iad.aaaaaaaaexample`` becomes ``ocid1.subnet...xample``.
    Short or non-OCID values are masked entirely rather than partially leaked.

    Idempotent: values pass through several layers on their way to a log line
    (a model's ``redacted_summary``, then :func:`redact_mapping`), and masking
    an already-masked value again would shorten it past the length threshold
    and collapse it to ``[REDACTED]`` — destroying the correlation identifier
    the masking exists to preserve.
    """
    if value is None:
        return REDACTED
    if not value:
        return ""
    if value == REDACTED or _ALREADY_MASKED_RE.match(value):
        return value
    if len(value) <= keep_head + keep_tail + 3:
        return REDACTED
    return f"{value[:keep_head]}...{value[-keep_tail:]}"


def mask_request_id(value: str | None) -> str:
    """Mask an ``opc-request-id`` so it can be quoted to Oracle support safely."""
    if not value:
        return REDACTED
    if len(value) <= 12:
        return REDACTED
    return f"{value[:8]}...{value[-4:]}"


def mask_url(value: str | None) -> str:
    """Reduce a URL to scheme and host so a webhook path/secret never appears."""
    if not value:
        return REDACTED
    match = re.match(r"^(https?)://([^/?#]+)", value)
    if not match:
        return REDACTED
    return f"{match.group(1)}://{match.group(2)}/{REDACTED}"


def _is_secret_key(key: str) -> bool:
    lowered = key.lower()
    if lowered in _SAFE_TOKEN_KEYS:
        return False
    return any(part in lowered for part in _SECRET_KEY_SUBSTRINGS)


def _is_ocid_key(key: str) -> bool:
    lowered = key.lower()
    return lowered.endswith(_OCID_KEY_SUFFIXES)


def redact_text(text: str) -> str:
    """Strip private keys, OCIDs, and URLs out of free-form text.

    Used on exception messages and any string that came back from a remote
    service, where the structure is unknown.
    """
    scrubbed = _PRIVATE_KEY_RE.sub(REDACTED, text)
    scrubbed = _OCID_RE.sub(lambda m: mask_ocid(m.group(0)), scrubbed)
    return _URL_RE.sub(lambda m: mask_url(m.group(0)), scrubbed)


def redact_value(key: str, value: Any) -> Any:
    """Redact a single key/value pair according to the key's meaning."""
    if _is_secret_key(key):
        return REDACTED
    if isinstance(value, str):
        if _is_ocid_key(key):
            return mask_ocid(value)
        return redact_text(value)
    return redact_mapping(value) if isinstance(value, Mapping) else _redact_any(value)


def _redact_any(value: Any) -> Any:
    if isinstance(value, Mapping):
        return redact_mapping(value)
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Sequence) and not isinstance(value, str | bytes):
        return [_redact_any(item) for item in value]
    return value


def redact_mapping(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Recursively redact a mapping destined for a log line or webhook body."""
    return {key: redact_value(str(key), value) for key, value in payload.items()}
