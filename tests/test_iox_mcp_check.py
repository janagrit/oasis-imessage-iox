"""IOX hosted-MCP checker against a fake IOX MCP server (JSON and SSE reply styles)."""

from __future__ import annotations

import io
import json

import httpx
import pytest

from oasis_imessage.iox_mcp_check import McpClient, McpCheckError, pick_text_arg, run_check

OFFER_TEXT = "Dashboard Merchant: Test print. Free. Pickup Table 4 by 6 PM."


def fake_iox(*, sse: bool = False, tools: list[dict] | None = None, status: int = 200):
    calls: list[dict] = []
    tools = tools if tools is not None else [{
        "name": "match_offer",
        "description": "Find a live offer for a shopper request",
        "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
    }]

    def handler(request: httpx.Request) -> httpx.Response:
        if status != 200:
            return httpx.Response(status)
        body = json.loads(request.content)
        calls.append({"body": body, "session": request.headers.get("mcp-session-id")})
        if "id" not in body:
            return httpx.Response(202)
        method = body["method"]
        if method == "initialize":
            result = {"protocolVersion": "2025-06-18", "serverInfo": {"name": "iox", "version": "1"}, "capabilities": {"tools": {}}}
        elif method == "tools/list":
            result = {"tools": tools}
        elif method == "tools/call":
            q = body["params"]["arguments"].get("query", "")
            text = OFFER_TEXT if "print" in q else "No live offer matches."
            result = {"content": [{"type": "text", "text": text}], "isError": False}
        else:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "error": {"code": -32601, "message": "nope"}})
        msg = {"jsonrpc": "2.0", "id": body["id"], "result": result}
        headers = {"mcp-session-id": "sess-1"}
        if sse:
            return httpx.Response(200, text=f"event: message\ndata: {json.dumps(msg)}\n\n", headers={**headers, "content-type": "text/event-stream"})
        return httpx.Response(200, json=msg, headers=headers)

    return httpx.MockTransport(handler), calls


@pytest.mark.parametrize("sse", [False, True])
def test_finds_dashboard_offer(sse: bool) -> None:
    transport, calls = fake_iox(sse=sse)
    out = io.StringIO()
    code = run_check(McpClient("https://iox.invalid/mcp", transport=transport), tool=None,
                     ask="I'm looking for a print I can pick up here today", expect="Test print", out=out)
    assert code == 0, out.getvalue()
    assert "Found expected offer text" in out.getvalue()
    assert calls[-1]["session"] == "sess-1"  # session id carried after initialize


def test_expect_mismatch_fails() -> None:
    transport, _ = fake_iox()
    out = io.StringIO()
    assert run_check(McpClient("https://iox.invalid/mcp", transport=transport), tool=None,
                     ask="coffee", expect="Test print", out=out) == 1


def test_list_only_without_ask() -> None:
    transport, calls = fake_iox()
    out = io.StringIO()
    assert run_check(McpClient("https://iox.invalid/mcp", transport=transport), tool=None, ask=None, expect=None, out=out) == 0
    assert "match_offer" in out.getvalue()
    assert not any(c["body"].get("method") == "tools/call" for c in calls)


def test_refuses_claim_or_wallet_tools() -> None:
    transport, calls = fake_iox(tools=[{"name": "claim_offer", "inputSchema": {"properties": {"query": {"type": "string"}}}}])
    out = io.StringIO()
    assert run_check(McpClient("https://iox.invalid/mcp", transport=transport), tool=None, ask="print", expect=None, out=out) == 2
    assert not any(c["body"].get("method") == "tools/call" for c in calls)


def test_phone_numbers_never_sent() -> None:
    transport, calls = fake_iox()
    run_check(McpClient("https://iox.invalid/mcp", transport=transport), tool=None,
              ask="print please, I'm +19175550123", expect=None, out=io.StringIO())
    sent = json.dumps([c["body"] for c in calls])
    assert "9175550123" not in sent


def test_auth_required_is_reported_clearly() -> None:
    transport, _ = fake_iox(status=401)
    with pytest.raises(McpCheckError, match="needs auth"):
        run_check(McpClient("https://iox.invalid/mcp", transport=transport), tool=None, ask=None, expect=None, out=io.StringIO())


def test_pick_text_arg() -> None:
    assert pick_text_arg({"properties": {"text": {"type": "string"}}}) == "text"
    assert pick_text_arg({"properties": {"need": {"type": "string"}}, "required": ["need"]}) == "need"
    assert pick_text_arg({"properties": {"n": {"type": "integer"}}}) is None
