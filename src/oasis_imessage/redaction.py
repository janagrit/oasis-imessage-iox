"""Redaction helpers for secrets, phone numbers, and iMessage handles."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from typing import Any

# Matches E.164 phone numbers like +14155551234 or +1 (415) 555-1234, keeping last 4 digits.
_E164_PHONE_RE = re.compile(
    r"(?<![\w-])\+\d{1,3}[\s().-]*\d{2,4}[\s().-]*\d{3}[\s.-]*(\d{4})(?![\w-])"
)

# Matches US/NANP formatted numbers like (415) 555-1234 or 415-555-1234 without touching ISO dates/UUIDs.
_NANP_PHONE_RE = re.compile(
    r"(?<![\w+:-])(?:\(\d{3}\)[\s.-]*|\d{3}[\s.])\d{3}[\s.-](\d{4})(?![\w-])"
)
_HYPHEN_NANP_RE = re.compile(
    r"(?<![\w+:-])([2-9]\d{2})-(\d{3})-(\d{4})(?![\w-])"
)

# Matches URI-prefixed handles like imessage:+14155551234 or sms:14155551234.
_URI_HANDLE_RE = re.compile(
    r"((?:imessage|sms|tel):)\+?\d[\d\s().-]{4,14}(\d{4})(?![\w-])",
    re.IGNORECASE,
)

# Matches email handles (e.g. Apple IDs in iMessage) keeping first char + domain.
_EMAIL_HANDLE_RE = re.compile(
    r"(?<![\w.])([A-Za-z0-9])([A-Za-z0-9._%+-]*)(@[A-Za-z0-9.-]+\.[A-Za-z]{2,})"
)

_HANDLE_FIELD_NAMES = frozenset(
    {
        "phone",
        "phone_number",
        "phonenumber",
        "handle",
        "sender_handle",
        "recipient_handle",
        "msisdn",
        "mobile",
        "from_phone",
        "to_phone",
    }
)

_SECRET_FIELD_NAMES = frozenset(
    {
        "api_key",
        "apikey",
        "x-api-key",
        "authorization",
        "secret",
        "token",
        "webhook_secret",
        "password",
    }
)


def redact_text(text: str, secrets: Iterable[str] = ()) -> str:
    """Redact configured secrets, phone numbers (keep last 4 digits), and email handles."""
    if not text:
        return text

    result = text
    for secret in secrets:
        if secret and len(secret) >= 4:
            result = result.replace(secret, "[REDACTED_SECRET]")

    result = _URI_HANDLE_RE.sub(r"\1***-***-\2", result)
    result = _E164_PHONE_RE.sub(r"***-***-\1", result)
    result = _NANP_PHONE_RE.sub(r"***-***-\1", result)
    result = _HYPHEN_NANP_RE.sub(r"***-***-\3", result)
    result = _EMAIL_HANDLE_RE.sub(r"\1***\3", result)
    return result


def _redact_bare_digits_handle(value: str) -> str:
    digits = re.sub(r"\D", "", value)
    if 7 <= len(digits) <= 15:
        return f"***-***-{digits[-4:]}"
    return value


def redact_payload(data: Any, secrets: Iterable[str] = ()) -> Any:
    """Recursively redact secrets and handles in dictionaries/lists before logging or saving fixtures."""
    secret_tuple = tuple(s for s in secrets if s)

    if isinstance(data, str):
        return redact_text(data, secret_tuple)

    if isinstance(data, list):
        return [redact_payload(item, secret_tuple) for item in data]

    if isinstance(data, tuple):
        return tuple(redact_payload(item, secret_tuple) for item in data)

    if isinstance(data, dict):
        cleaned: dict[Any, Any] = {}
        for key, value in data.items():
            key_lower = str(key).lower()
            if key_lower in _SECRET_FIELD_NAMES and value:
                cleaned[key] = "[REDACTED_SECRET]"
            elif key_lower in _HANDLE_FIELD_NAMES and isinstance(value, str):
                redacted = redact_text(value, secret_tuple)
                if redacted == value:
                    redacted = _redact_bare_digits_handle(value)
                cleaned[key] = redacted
            else:
                cleaned[key] = redact_payload(value, secret_tuple)
        return cleaned

    return data


class RedactingLogFilter(logging.Filter):
    """Logging filter that scrubs secrets and phone handles from all formatted log records."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self._secrets = tuple(s for s in secrets if s)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        record.msg = redact_text(rendered, self._secrets)
        record.args = ()
        if record.exc_text:
            record.exc_text = redact_text(record.exc_text, self._secrets)
        return True


def configure_safe_logging(
    level: int = logging.INFO,
    secrets: Iterable[str] = (),
) -> None:
    """Configure root logging with automatic secret & phone-handle redaction."""
    root = logging.getLogger()
    root.setLevel(level)
    if not root.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
        )
        root.addHandler(handler)

    log_filter = RedactingLogFilter(secrets=secrets)
    for handler in root.handlers:
        handler.filters = [
            f for f in handler.filters if not isinstance(f, RedactingLogFilter)
        ]
        handler.addFilter(log_filter)
