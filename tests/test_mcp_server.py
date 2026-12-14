"""Moisha MCP endpoint tests: protocol handshake, 6-tool round trip, and URL-token security."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from oasis_imessage.config import Settings
from oasis_imessage.moisha_server import init_secrets
from oasis_imessage.moisha_service import MoishaService
from oasis_imessage.webhook_server import create_app

TOKEN = "m" * 40


@pytest.fixture()
def setup(tmp_path: Path) -> tuple[TestClient, MoishaService]:
    moisha = MoishaService(tmp_path / "moisha_state.json", allow_network=False)
    settings = Settings(
        oasis_api_key="k",
        webhook_secret="w",
        mcp_path_token=TOKEN,
        state_path=tmp_path / "st.json",
        moisha_state_path=tmp_path / "moisha_state.json",
    )
    return TestClient(create_app(None, settings, moisha=moisha)), moisha


def rpc(
    client: TestClient,
    method: str,
    params: dict | None = None,
    req_id: int | None = 1,
    token: str = TOKEN,
):
    body: dict = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if req_id is not None:
        body["id"] = req_id
    return client.post(f"/mcp/{token}", json=body)


def call_tool(client: TestClient, name: str, arguments: dict | None = None) -> tuple[bool, str]:
    r = rpc(client, "tools/call", {"name": name, "arguments": arguments or {}})
    assert r.status_code == 200
    res = r.json()["result"]
    return res["isError"], res["content"][0]["text"]


def test_handshake_and_moisha_tool_listing(setup) -> None:
    client, _ = setup
    init = rpc(
        client,
        "initialize",
        {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "oasis"}},
    )
    assert init.json()["result"]["protocolVersion"] == "2025-06-18"
    assert init.json()["result"]["serverInfo"]["name"] == "moisha-mcp"
    assert rpc(client, "notifications/initialized", req_id=None).status_code == 202

    tools = rpc(client, "tools/list").json()["result"]["tools"]
    names = [t["name"] for t in tools]
    assert names == [
        "moisha_get_overview",
        "moisha_register_property",
        "moisha_update_my_price",
        "moisha_add_competitor",
        "moisha_check_prices",
        "moisha_get_price_changes",
    ]
    assert rpc(client, "ping").json()["result"] == {}


def test_full_moisha_mcp_workflow(setup) -> None:
    client, _ = setup

    # 1. Empty overview initially
    is_err, text = call_tool(client, "moisha_get_overview")
    assert not is_err and "No property registered" in text

    # 2. Non-US property rejected
    is_err, text = call_tool(
        client,
        "moisha_register_property",
        {"address_or_zip": "Toronto, Canada", "bedrooms": 2, "nightly_price": 200},
    )
    assert is_err and "United States only" in text

    # 3. Register US 3BR property in Austin, TX 78704
    is_err, text = call_tool(
        client,
        "moisha_register_property",
        {
            "airbnb_url": "https://www.airbnb.com/rooms/31249608",
            "address_or_zip": "Austin, TX 78704",
            "name": "South Congress 3BR Bungalow",
            "bedrooms": 3,
            "nightly_price": 250,
        },
    )
    assert not is_err and "South Congress 3BR Bungalow" in text

    # 4. Add primary 3BR competitor and excluded studio
    is_err, text = call_tool(
        client,
        "moisha_add_competitor",
        {"name": "Travis Heights 3BR Home", "nightly_price": 300, "bedrooms": 3},
    )
    assert not is_err and "PRIMARY" in text

    is_err, text = call_tool(
        client,
        "moisha_add_competitor",
        {"name": "Bouldin Studio", "nightly_price": 140, "bedrooms": 0, "property_type": "studio"},
    )
    assert not is_err and "EXCLUDED" in text

    # 5. Overview shows $300 primary average (studio excluded) -> $250 is -16.7% (opportunity)
    is_err, text = call_tool(client, "moisha_get_overview")
    assert not is_err
    assert "$300/night avg" in text
    assert "opportunity" in text

    # 6. Check prices with an observed competitor drop ($300 -> $255)
    is_err, text = call_tool(
        client,
        "moisha_check_prices",
        {"observed_prices": {"Travis Heights": 255}},
    )
    assert not is_err and "$300 -> $255/night (-15.0%)" in text

    # 7. Get price changes feed
    is_err, text = call_tool(client, "moisha_get_price_changes", {"limit": 5})
    assert not is_err and "Travis Heights 3BR Home" in text

    # 8. Update host's own nightly price
    is_err, text = call_tool(client, "moisha_update_my_price", {"nightly_price": 260})
    assert not is_err and "Your rate: $260/night" in text


def test_wrong_token_gets_404_and_get_gets_405(setup) -> None:
    client, _ = setup
    assert rpc(client, "ping", token="wrong-token").status_code == 404
    assert client.get("/mcp/wrong-token").status_code == 404
    assert client.get(f"/mcp/{TOKEN}").status_code == 405


def test_jsonrpc_error_shapes_and_batches(setup) -> None:
    client, _ = setup
    assert rpc(client, "unknown_method").json()["error"]["code"] == -32601
    assert rpc(client, "tools/call", {"name": "unknown_tool"}).json()["error"]["code"] == -32602
    bad = client.post(f"/mcp/{TOKEN}", content=b"{bad", headers={"content-type": "application/json"})
    assert bad.status_code == 400 and bad.json()["error"]["code"] == -32700

    batch = client.post(
        f"/mcp/{TOKEN}",
        json=[
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 9, "method": "ping"},
        ],
    )
    assert batch.json() == [{"jsonrpc": "2.0", "id": 9, "result": {}}]


def test_short_token_refused(tmp_path: Path) -> None:
    moisha = MoishaService(tmp_path / "m.json", allow_network=False)
    with pytest.raises(ValueError):
        create_app(None, Settings(oasis_api_key="k", mcp_path_token="short"), moisha=moisha)


def test_init_secrets_preserves_existing(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("OASIS_API_KEY=keep-me\nMCP_PATH_TOKEN=\n")
    added = init_secrets(env)
    assert added == ["OASIS_WEBHOOK_SECRET", "MCP_PATH_TOKEN"]
    content = env.read_text()
    assert "OASIS_API_KEY=keep-me" in content
    assert init_secrets(env) == []
    assert oct(env.stat().st_mode)[-3:] == "600"
