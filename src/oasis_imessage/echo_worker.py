"""Phase 1.3 Round-Trip Echo Worker (with labeled polling fallback and persistent dedup)."""

from __future__ import annotations

import collections
import logging
import time
from collections.abc import Callable
from typing import Any

from oasis_imessage.config import Settings
from oasis_imessage.models import NormalizedMessage
from oasis_imessage.oasis_client import OasisAuthError, OasisClient, OasisConfigError
from oasis_imessage.state import ProcessedMessageStore

logger = logging.getLogger(__name__)

_NON_HUMAN_SENDER_TYPES = frozenset({"agent", "assistant", "bot", "system", "tool", "chief_of_staff"})
# Oasis marks built-in/onboarding posts with message_type="system" (seen in live discovery 2026-12-11).
_NON_HUMAN_MESSAGE_TYPES = frozenset({"system"})


def order_messages_chronologically(messages: list[NormalizedMessage]) -> list[NormalizedMessage]:
    """Order messages oldest-first, preserving burst arrival order whether API returns asc or desc."""
    if len(messages) <= 1:
        return list(messages)

    items = list(messages)
    first_ts = items[0].sort_ts
    last_ts = items[-1].sort_ts
    if first_ts is not None and last_ts is not None and first_ts > last_ts:
        # API returned newest-first; reverse first so ties preserve arrival order.
        items.reverse()

    if all(m.sort_ts is not None for m in items):
        items.sort(key=lambda m: m.sort_ts or 0.0)
    return items


class EchoWorker:
    """Processes inbound Oasis messages and replies `echo: <text>` in the same room/thread."""

    def __init__(
        self,
        client: OasisClient,
        settings: Settings,
        store: ProcessedMessageStore,
        *,
        bootstrap_existing: bool = True,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._client = client
        self._settings = settings
        self._store = store
        self._bootstrap_existing = bootstrap_existing
        self._sleep_fn = sleep_fn
        self._org_id: str | None = None
        # Short ring buffer of recent outbound (room_id, text) pairs to prevent self-echo races
        # even when an API key posts under the workspace owner's user identity.
        self._recent_outbound: collections.deque[tuple[str, str]] = collections.deque(maxlen=128)

    @property
    def org_id(self) -> str | None:
        return self._org_id

    def startup(self) -> str:
        """Verify API key and cache `org_id` on startup. Fails fast on 401/config errors."""
        self._org_id = self._client.ensure_org_id()
        logger.info(
            "Connected to Oasis organization org_id=%s (inbound_mode=%s, reply_mode=%s)",
            self._org_id,
            self._settings.inbound_mode,
            self._settings.reply_mode,
        )
        return self._org_id

    def _is_outbound_or_self(self, msg: NormalizedMessage) -> bool:
        if msg.sender_type in _NON_HUMAN_SENDER_TYPES:
            return True
        message_type = msg.raw.get("message_type")
        if isinstance(message_type, str) and message_type.lower() in _NON_HUMAN_MESSAGE_TYPES:
            return True
        if msg.sender_id and msg.sender_id in self._settings.oasis_self_sender_ids:
            return True
        if (msg.room_id, msg.text) in self._recent_outbound:
            self._recent_outbound.remove((msg.room_id, msg.text))
            return True
        return False

    def handle_inbound(self, msg: NormalizedMessage) -> str | None:
        """Process a single normalized inbound message.

        Returns the echo string if processed, or `None` if skipped (duplicate/outbound/empty).
        """
        if self._store.is_processed(msg.message_id):
            return None

        if self._is_outbound_or_self(msg):
            self._store.mark_processed(
                msg.message_id, room_id=msg.room_id, cursor=msg.message_id
            )
            return None

        cleaned_text = msg.text.strip()
        if not cleaned_text:
            self._store.mark_processed(
                msg.message_id, room_id=msg.room_id, cursor=msg.message_id
            )
            return None

        reply_text = f"echo: {cleaned_text}"
        logger.info(
            "Inbound message id=%s room_id=%s sender_id=%s handle=%s -> replying in same thread",
            msg.message_id,
            msg.room_id,
            msg.sender_id,
            msg.sender_handle or "n/a",
        )

        if self._settings.reply_mode == "teammate-sends":
            # FALLBACK: teammate-sends — caller/tool returns text for the Oasis teammate to post.
            self._store.mark_processed(
                msg.message_id, room_id=msg.room_id, cursor=msg.message_id
            )
            return reply_text

        self._recent_outbound.append((msg.room_id, reply_text))
        created = self._client.post_message(msg.room_id, reply_text)
        outbound_id = str(created.get("id") or created.get("message_id") or "")
        self._store.mark_processed(
            msg.message_id,
            outbound_id,
            room_id=msg.room_id,
            cursor=outbound_id or msg.message_id,
        )
        return reply_text

    def _target_room_ids(self) -> list[str]:
        if self._settings.oasis_room_id:
            return [self._settings.oasis_room_id]
        rooms = self._client.list_rooms()
        return [
            str(r.get("id") or r.get("room_id"))
            for r in rooms
            if r.get("id") or r.get("room_id")
        ]

    # FALLBACK: polling — used when Oasis workflow event triggers / webhooks are unavailable.
    def poll_once(self) -> list[str]:
        """Poll target room(s) once, preserving message order and persistent deduplication."""
        replies: list[str] = []
        for room_id in self._target_room_ids():
            raw_messages: list[dict[str, Any]] = self._client.list_messages(room_id)
            normalized = [
                norm
                for raw in raw_messages
                if (norm := NormalizedMessage.from_raw(raw, fallback_room_id=room_id)) is not None
            ]
            ordered = order_messages_chronologically(normalized)

            if self._bootstrap_existing and not self._store.is_room_bootstrapped(room_id):
                existing_ids = [m.message_id for m in ordered]
                self._store.mark_room_bootstrapped(room_id, existing_ids)
                logger.info(
                    "FALLBACK: polling — bootstrapped room_id=%s (%d existing message(s) marked seen)",
                    room_id,
                    len(existing_ids),
                )
                continue

            for msg in ordered:
                reply = self.handle_inbound(msg)
                if reply is not None:
                    replies.append(reply)

        return replies

    # FALLBACK: polling — continuous loop polling every 2–3s (`OASIS_POLL_INTERVAL_SEC`).
    def run_polling_loop(self, *, max_cycles: int | None = None) -> None:
        self.startup()
        logger.info(
            "Starting active FALLBACK: polling loop (interval=%.2fs, state=%s)",
            self._settings.poll_interval_sec,
            self._settings.state_path,
        )
        cycles = 0
        while max_cycles is None or cycles < max_cycles:
            try:
                self.poll_once()
            except (OasisAuthError, OasisConfigError):
                logger.error("Fatal Oasis authentication/configuration failure; stopping worker.")
                raise
            except Exception as exc:
                logger.error("Transient error during polling cycle: %s", exc)
            cycles += 1
            if max_cycles is None or cycles < max_cycles:
                self._sleep_fn(self._settings.poll_interval_sec)
