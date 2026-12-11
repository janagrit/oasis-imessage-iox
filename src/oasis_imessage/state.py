"""Persistent message deduplication and room cursor store."""

from __future__ import annotations

import json
import os
from pathlib import Path


class ProcessedMessageStore:
    """Persists processed message IDs, bootstrapped rooms, and cursors across restarts."""

    def __init__(self, path: Path, *, max_ids: int = 10_000) -> None:
        self._path = path
        self._max_ids = max_ids
        self._ordered_ids: list[str] = []
        self._id_set: set[str] = set()
        self._bootstrapped_rooms: set[str] = set()
        self._cursors: dict[str, str] = {}
        self._load()

    @property
    def path(self) -> Path:
        return self._path

    def _load(self) -> None:
        if not self._path.exists():
            return
        raw = json.loads(self._path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return

        for mid in raw.get("processed_ids", []):
            if isinstance(mid, str) and mid not in self._id_set:
                self._ordered_ids.append(mid)
                self._id_set.add(mid)

        for rid in raw.get("bootstrapped_rooms", []):
            if isinstance(rid, str):
                self._bootstrapped_rooms.add(rid)

        cursors = raw.get("cursors", {})
        if isinstance(cursors, dict):
            for k, v in cursors.items():
                if isinstance(k, str) and isinstance(v, str):
                    self._cursors[k] = v

    def save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self._path.with_suffix(self._path.suffix + ".tmp")
        payload = {
            "bootstrapped_rooms": sorted(self._bootstrapped_rooms),
            "cursors": self._cursors,
            "processed_ids": self._ordered_ids[-self._max_ids :],
        }
        tmp_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp_path, self._path)

    def is_processed(self, message_id: str) -> bool:
        return message_id in self._id_set

    def is_room_bootstrapped(self, room_id: str) -> bool:
        return room_id in self._bootstrapped_rooms

    def mark_room_bootstrapped(self, room_id: str, existing_ids: list[str]) -> None:
        self._bootstrapped_rooms.add(room_id)
        for mid in existing_ids:
            self._add_id_in_memory(mid)
        if existing_ids:
            self._cursors[room_id] = existing_ids[-1]
        self.save()

    def mark_processed(
        self,
        *message_ids: str,
        room_id: str | None = None,
        cursor: str | None = None,
    ) -> None:
        changed = False
        for mid in message_ids:
            if mid and self._add_id_in_memory(mid):
                changed = True
        if room_id and cursor and self._cursors.get(room_id) != cursor:
            self._cursors[room_id] = cursor
            changed = True
        if changed:
            self.save()

    def get_cursor(self, room_id: str) -> str | None:
        return self._cursors.get(room_id)

    def _add_id_in_memory(self, message_id: str) -> bool:
        if message_id in self._id_set:
            return False
        self._ordered_ids.append(message_id)
        self._id_set.add(message_id)
        if len(self._ordered_ids) > self._max_ids:
            evicted = self._ordered_ids.pop(0)
            self._id_set.discard(evicted)
        return True
