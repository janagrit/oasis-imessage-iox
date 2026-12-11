"""Custom-connector (MCP) endpoint: protocol handshake, tool call round trip, and URL-token access control."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from oasis_imessage.config import Settings
from oasis_imessage.iox_client import MockIoxClient
from oasis_imessage.shop_flow import SessionStore, ShopFlow
from oasis_imessage.shop_server import init_secrets
from oasis_imessage.webhook_server import create_app

TOKEN = "t" * 40
ASK = "I'm looking for a print I can pick up here today."


@pytest.fixture()
def setup(tmp_path: Path) -> tuple[TestClient, MockIoxClient]:
    iox = MockIoxClient()
    flow = ShopFlow(iox, SessionStore(tmp_path / "s.json"), id_salt="salt", phase="full")
    settings = Settings(oasis_api_key="k", webhook_secret="w", mcp_path_token=TOKEN, state_path=tmp_path / "st.json")
    return TestClient(create_app(None, settings, shop=flow)), iox


def rpc(client: TestClient, method: str, params: dict | None = None, req_id: int | None = 1, token: str = TOKEN):
    body: dict = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if req_id is not None:
        body["id"] = req_id
    return client.post(f"/mcp/{token}", json=body)


def call(client: TestClient, text: str, thread: str = "chat-1", mid: str | None = None) -> str:
    args = {"text": text, "thread_id": thread} | ({"message_id": mid} if mid else {})
    r = rpc(client, "tools/call", {"name": "iox_shop", "arguments": args})
    assert r.status_code == 200 and r.json()["result"]["isError"] is False
    return r.json()["result"]["content"][0]["text"]


def test_handshake_and_tool_listing(setup) -> None:
    client, _ = setup
    init = rpc(client, "initialize", {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "oasis"}})
    assert init.json()["result"]["protocolVersion"] == "2025-03-26"
    assert "tools" in init.json()["result"]["capabilities"]
    assert rpc(client, "notifications/initialized", req_id=None).status_code == 202
    tools = rpc(client, "tools/list").json()["result"]["tools"]
    assert [t["name"] for t in tools] == ["iox_shop"]
    assert tools[0]["inputSchema"]["required"] == ["text", "thread_id"]
    assert rpc(client, "ping").json()["result"] == {}


def test_unknown_protocol_version_gets_latest(setup) -> None:
    client, _ = setup
    assert rpc(client, "initialize", {"protocolVersion": "1999-01-01"}).json()["result"]["protocolVersion"] == "2025-06-18"


def test_shop_round_trip_through_connector(setup) -> None:
    client, iox = setup
    offer = call(client, ASK, mid="m1")
    assert "Reply CLAIM" in offer and offer.startswith("(rehearsal")
    assert "claim is confirmed" in call(client, "CLAIM", mid="m2")
    assert "already claimed" in call(client, "CLAIM", mid="m3")
    assert len(iox.claims) == 1


def test_wrong_token_is_indistinguishable_from_missing_route(setup) -> None:
    client, iox = setup
    r = rpc(client, "tools/call", {"name": "iox_shop", "arguments": {"text": "CLAIM", "thread_id": "x"}}, token="wrong")
    assert r.status_code == 404
    assert client.get("/mcp/wrong").status_code == 404
    assert iox.claim_calls == 0


def test_get_cannot_claim(setup) -> None:
    client, iox = setup
    call(client, ASK)
    assert client.get(f"/mcp/{TOKEN}").status_code == 405
    assert iox.claim_calls == 0


def test_errors_are_jsonrpc_shaped(setup) -> None:
    client, _ = setup
    assert rpc(client, "nope").json()["error"]["code"] == -32601
    assert rpc(client, "tools/call", {"name": "other"}).json()["error"]["code"] == -32602
    missing = rpc(client, "tools/call", {"name": "iox_shop", "arguments": {"text": "hi"}}).json()["result"]
    assert missing["isError"] is True
    bad = client.post(f"/mcp/{TOKEN}", content=b"{not json", headers={"content-type": "application/json"})
    assert bad.status_code == 400 and bad.json()["error"]["code"] == -32700


def test_batch_requests(setup) -> None:
    client, _ = setup
    r = client.post(f"/mcp/{TOKEN}", json=[
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 7, "method": "ping"},
    ])
    assert r.json() == [{"jsonrpc": "2.0", "id": 7, "result": {}}]


def test_short_token_refused(tmp_path: Path) -> None:
    flow = ShopFlow(MockIoxClient(), SessionStore(tmp_path / "s.json"), id_salt="salt")
    with pytest.raises(ValueError):
        create_app(None, Settings(oasis_api_key="k", webhook_secret="w", mcp_path_token="short"), shop=flow)


def test_init_secrets_fills_only_missing_and_keeps_existing(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("OASIS_API_KEY=keep-me\nSHOP_ID_SALT=existing\nMCP_PATH_TOKEN=\n")
    added = init_secrets(env)
    assert added == ["OASIS_WEBHOOK_SECRET", "MCP_PATH_TOKEN"]
    text = env.read_text()
    assert "OASIS_API_KEY=keep-me" in text and "SHOP_ID_SALT=existing" in text
    assert text.count("MCP_PATH_TOKEN=") == 1 and len(text.split("MCP_PATH_TOKEN=")[1].split()[0]) >= 40
    assert init_secrets(env) == []
    assert oct(env.stat().st_mode)[-3:] == "600"
