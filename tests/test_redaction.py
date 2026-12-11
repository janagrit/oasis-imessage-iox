from __future__ import annotations

import logging

from oasis_imessage.redaction import RedactingLogFilter, redact_payload, redact_text


def test_redact_phone_keeps_last_four_and_preserves_iso_uuid() -> None:
    raw = (
        "Inbound from +1 (415) 555-9876 and imessage:+12125550199 "
        "at 2026-12-11T12:16:50-05:00 in room f886c3d2-4f4f-46b9-8f6a-1d8399fe537c"
    )
    redacted = redact_text(raw, secrets=("sk_oasis_live_123456",))
    assert "415" not in redacted
    assert "212" not in redacted
    assert "***-***-9876" in redacted
    assert "***-***-0199" in redacted
    # Timestamps and UUIDs must remain intact
    assert "2026-12-11T12:16:50-05:00" in redacted
    assert "f886c3d2-4f4f-46b9-8f6a-1d8399fe537c" in redacted


def test_redact_payload_scrubs_secrets_handles_and_emails() -> None:
    sample = {
        "id": "msg_01",
        "sender": {
            "id": "user_9",
            "phone": "19175554321",
            "email": "sender.person@icloud.com",
        },
        "x-api-key": "oasis_super_secret_key",
        "content": "ping from 917-555-4321 using oasis_super_secret_key",
    }
    cleaned = redact_payload(sample, secrets=("oasis_super_secret_key",))
    assert cleaned["x-api-key"] == "[REDACTED_SECRET]"
    assert cleaned["sender"]["phone"] == "***-***-4321"
    assert cleaned["sender"]["email"] == "s***@icloud.com"
    assert "oasis_super_secret_key" not in cleaned["content"]
    assert "917-555" not in cleaned["content"]
    assert "4321" in cleaned["content"]


def test_logging_filter_scrubs_secrets_and_phones(caplog: object) -> None:
    logger = logging.getLogger("test_redaction_logger")
    record = logging.LogRecord(
        name="test_redaction_logger",
        level=logging.INFO,
        pathname=__file__,
        lineno=10,
        msg="Caller %s used key %s",
        args=("+16465558899", "oasis_top_secret_999"),
        exc_info=None,
    )
    log_filter = RedactingLogFilter(secrets=("oasis_top_secret_999",))
    assert log_filter.filter(record) is True
    rendered = record.getMessage()
    assert "oasis_top_secret_999" not in rendered
    assert "646555" not in rendered
    assert "***-***-8899" in rendered
