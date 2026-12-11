"""Normalized representation of Oasis room/inbound messages."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any


def _first_str(mapping: dict[str, Any], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        val = mapping.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, int):
            return str(val)
    return None


def _parse_sort_ts(raw_ts: str | int | float | None) -> float | None:
    if raw_ts is None:
        return None
    if isinstance(raw_ts, (int, float)):
        return float(raw_ts)
    if isinstance(raw_ts, str):
        cleaned = raw_ts.strip()
        if not cleaned:
            return None
        try:
            return float(cleaned)
        except ValueError:
            pass
        iso = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
        try:
            return datetime.fromisoformat(iso).timestamp()
        except ValueError:
            return None
    return None


@dataclass(frozen=True)
class NormalizedMessage:
    message_id: str
    room_id: str
    text: str
    sender_id: str | None
    sender_type: str | None
    sender_handle: str | None
    timestamp_raw: str | None
    sort_ts: float | None
    raw: dict[str, Any]

    @classmethod
    def from_raw(
        cls,
        payload: dict[str, Any],
        *,
        fallback_room_id: str | None = None,
    ) -> NormalizedMessage | None:
        """Extract normalized fields from an Oasis message dict or webhook envelope."""
        msg_obj = payload
        for nested_key in ("message", "data"):
            candidate = payload.get(nested_key)
            if isinstance(candidate, dict) and (
                "id" in candidate or "message_id" in candidate or "content" in candidate or "text" in candidate
            ):
                msg_obj = candidate
                break

        message_id = _first_str(msg_obj, ("id", "message_id", "uuid"))
        room_id = (
            _first_str(msg_obj, ("room_id", "thread_id", "channel_id"))
            or _first_str(payload, ("room_id", "thread_id", "channel_id"))
            or fallback_room_id
        )
        if not message_id or not room_id:
            return None

        text = (
            _first_str(msg_obj, ("content", "text", "body", "message"))
            or ""
        )

        sender_obj = msg_obj.get("sender") or msg_obj.get("author") or msg_obj.get("user")
        sender_id: str | None = None
        sender_type: str | None = None
        sender_handle: str | None = None

        if isinstance(sender_obj, dict):
            sender_id = _first_str(sender_obj, ("id", "user_id", "agent_id", "member_id"))
            sender_type = _first_str(sender_obj, ("type", "role", "sender_type", "kind"))
            sender_handle = _first_str(sender_obj, ("phone", "phone_number", "handle", "email"))
        elif isinstance(sender_obj, str) and sender_obj.strip():
            sender_id = sender_obj.strip()

        sender_id = sender_id or _first_str(
            msg_obj, ("sender_id", "author_id", "user_id", "agent_id", "member_id")
        )
        sender_type = sender_type or _first_str(
            msg_obj, ("sender_type", "author_type", "role")
        )
        if not sender_type and msg_obj.get("agent_id"):
            sender_type = "agent"

        sender_handle = sender_handle or _first_str(
            msg_obj, ("sender_handle", "phone", "phone_number", "handle", "from_phone")
        )

        ts_val = (
            msg_obj.get("created_at")
            or msg_obj.get("timestamp")
            or msg_obj.get("sent_at")
            or msg_obj.get("inserted_at")
        )
        ts_raw = str(ts_val) if ts_val is not None else None
        sort_ts = _parse_sort_ts(ts_val)

        return cls(
            message_id=message_id,
            room_id=room_id,
            text=text,
            sender_id=sender_id,
            sender_type=sender_type.lower() if sender_type else None,
            sender_handle=sender_handle,
            timestamp_raw=ts_raw,
            sort_ts=sort_ts,
            raw=msg_obj,
        )
