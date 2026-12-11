from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from oasis_imessage.config import Settings
from oasis_imessage.echo_worker import EchoWorker
from oasis_imessage.oasis_client import OasisClient
from oasis_imessage.state import ProcessedMessageStore
from oasis_imessage.webhook_server import create_app


class FakeOasisBackend:
    """In-memory Oasis workspace & room backend for deterministic Phase 1 acceptance tests."""

    def __init__(self, *, newest_first: bool = True) -> None:
        self.newest_first = newest_first
        self.org_id = "org_demo_1"
        self.rooms = [{"id": "room_imsg_1", "name": "iMessage Thread"}]
        self.messages: list[dict[str, Any]] = []
        self.posted_History: list[tuple[str, str]] = []
        self._seq = 0

    def add_inbound(
        self,
        text: str,
        *,
        room_id: str = "room_imsg_1",
        sender_id: str = "user_iphone_1",
        sender_type: str = "user",
        created_at: str | None = None,
    ) -> dict[str, Any]:
        self._seq += 1
        msg = {
            "id": f"msg_in_{self._seq}",
            "room_id": room_id,
            "content": text,
            "sender": {"id": sender_id, "type": sender_type, "phone": "+14155551234"},
            "created_at": created_at or f"2026-12-11T12:20:{self._seq:02d}Z",
        }
        self.messages.append(msg)
        return msg

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/api/v1/me/organization":
            return httpx.Response(200, json={"org_id": self.org_id})
        if request.method == "GET" and path == f"/api/v1/organizations/{self.org_id}/rooms":
            return httpx.Response(200, json={"rooms": self.rooms})
        if request.method == "GET" and path == "/api/v1/rooms/room_imsg_1/messages":
            msgs = list(reversed(self.messages)) if self.newest_first else list(self.messages)
            return httpx.Response(200, json={"messages": msgs})
        if request.method == "POST" and path == "/api/v1/rooms/room_imsg_1/messages":
            import json

            body = json.loads(request.content.decode("utf-8"))
            self._seq += 1
            # Simulate API key posting as the workspace owner's user account!
            created = {
                "id": f"msg_out_{self._seq}",
                "room_id": "room_imsg_1",
                "content": body["content"],
                "sender": {"id": "user_iphone_1", "type": "user"},
                "created_at": f"2026-12-11T12:20:{self._seq:02d}Z",
            }
            self.messages.append(created)
            self.posted_History.append(("room_imsg_1", body["content"]))
            return httpx.Response(201, json=created)
        return httpx.Response(404, json={"error": f"Unhandled {request.method} {path}"})


def _make_worker(
    backend: FakeOasisBackend,
    state_path: Path,
    *,
    bootstrap_existing: bool = True,
) -> tuple[OasisClient, EchoWorker]:
    settings = Settings(
        oasis_api_key="test-key",
        oasis_room_id="room_imsg_1",
        oasis_agent_id="agent_teammate_1",
        state_path=state_path,
    )
    client = OasisClient("test-key", transport=httpx.MockTransport(backend.handler))
    store = ProcessedMessageStore(state_path)
    worker = EchoWorker(client, settings, store, bootstrap_existing=bootstrap_existing)
    worker.startup()
    return client, worker


def test_bootstrap_skips_preexisting_history_then_echoes_ping(tmp_path: Path) -> None:
    """Acceptance Test #1: pre-existing messages are seeded on boot; new 'ping' -> 'echo: ping'."""
    backend = FakeOasisBackend(newest_first=True)
    backend.add_inbound("old yesterday message")

    state_file = tmp_path / "state.json"
    client, worker = _make_worker(backend, state_file)
    try:
        # First poll seeds existing room history without spamming old threads
        assert worker.poll_once() == []
        assert backend.posted_History == []

        # User sends "ping"
        backend.add_inbound("ping")
        assert worker.poll_once() == ["echo: ping"]
        assert backend.posted_History == [("room_imsg_1", "echo: ping")]

        # Next poll does NOT re-echo our own outbound reply even when sender_id matches owner
        assert worker.poll_once() == []
        assert len(backend.posted_History) == 1
    finally:
        client.close()


def test_three_fast_texts_echoed_in_order_and_survive_restart(tmp_path: Path) -> None:
    """Acceptance Tests #2 and #3: 3 fast texts echoed in order, no duplicates across worker restart."""
    backend = FakeOasisBackend(newest_first=True)
    state_file = tmp_path / "state.json"

    client1, worker1 = _make_worker(backend, state_file)
    try:
        worker1.poll_once()  # bootstrap empty room

        # Burst of 3 fast texts (including two within the exact same timestamp second!)
        backend.add_inbound("first", created_at="2026-12-11T12:25:01Z")
        backend.add_inbound("second", created_at="2026-12-11T12:25:01Z")
        backend.add_inbound("third", created_at="2026-12-11T12:25:02Z")

        replies = worker1.poll_once()
        assert replies == ["echo: first", "echo: second", "echo: third"]
        assert [text for _, text in backend.posted_History] == [
            "echo: first",
            "echo: second",
            "echo: third",
        ]
    finally:
        client1.close()

    # Restart a brand-new worker instance pointed at the same state file
    client2, worker2 = _make_worker(backend, state_file)
    try:
        assert worker2.poll_once() == []
        assert len(backend.posted_History) == 3

        # A new message after restart IS processed cleanly
        backend.add_inbound("after restart", created_at="2026-12-11T12:26:00Z")
        assert worker2.poll_once() == ["echo: after restart"]
        assert len(backend.posted_History) == 4
    finally:
        client2.close()


def test_webhook_and_teammate_tool_modes(tmp_path: Path) -> None:
    """Verifies Option A (/inbound/oasis) and Option B (/tools/echo + FALLBACK: teammate-sends)."""
    backend = FakeOasisBackend()
    state_file = tmp_path / "webhook_state.json"
    settings = Settings(
        oasis_api_key="test-key",
        inbound_mode="webhook",
        reply_mode="rest-room",
        state_path=state_file,
        webhook_secret="hook-secret-123",
    )
    client = OasisClient("test-key", transport=httpx.MockTransport(backend.handler))
    worker = EchoWorker(client, settings, ProcessedMessageStore(state_file), bootstrap_existing=False)
    worker.startup()
    app = create_app(worker, settings)

    with TestClient(app) as http:
        # Missing webhook secret rejected
        unauth = http.post("/inbound/oasis", json={"id": "m1", "room_id": "room_imsg_1", "content": "hi"})
        assert unauth.status_code == 401

        # Valid webhook triggers reply in the exact same room and deduplicates retries
        resp1 = http.post(
            "/inbound/oasis",
            headers={"X-Webhook-Secret": "hook-secret-123"},
            json={"id": "m1", "room_id": "room_imsg_1", "content": "ping"},
        )
        assert resp1.status_code == 200
        assert resp1.json()["reply"] == "echo: ping"
        assert backend.posted_History == [("room_imsg_1", "echo: ping")]

        resp_dup = http.post(
            "/inbound/oasis",
            headers={"X-Webhook-Secret": "hook-secret-123"},
            json={"id": "m1", "room_id": "room_imsg_1", "content": "ping"},
        )
        assert resp_dup.status_code == 200
        assert resp_dup.json()["processed"] is False
        assert len(backend.posted_History) == 1

        # Option B teammate tool endpoint
        tool_resp = http.post(
            "/tools/echo",
            headers={"X-Webhook-Secret": "hook-secret-123"},
            json={"text": "hello tool", "room_id": "room_imsg_1", "message_id": "m_tool_1"},
        )
        assert tool_resp.status_code == 200
        assert tool_resp.json()["reply"] == "echo: hello tool"

    client.close()


def test_oasis_system_and_chief_of_staff_messages_are_not_echoed(tmp_path: Path) -> None:
    """Shape seen in live discovery: onboarding posts use sender_type=chief_of_staff, message_type=system."""
    backend = FakeOasisBackend(newest_first=True)
    client, worker = _make_worker(backend, tmp_path / "state.json")
    try:
        assert worker.poll_once() == []
        backend._seq += 1
        backend.messages.append(
            {
                "id": f"msg_sys_{backend._seq}",
                "room_id": "room_imsg_1",
                "content": "Oasis onboarding, not a message from the owner.",
                "sender_id": "00000000-0000-0000-0000-000000000001",
                "sender_type": "chief_of_staff",
                "message_type": "system",
                "sent_at": "2026-12-11T12:30:00Z",
            }
        )
        backend.add_inbound("ping", created_at="2026-12-11T12:31:00Z")
        assert worker.poll_once() == ["echo: ping"]
        assert backend.posted_History == [("room_imsg_1", "echo: ping")]
    finally:
        client.close()
