"""Remote MCP endpoint ("custom connector") exposing one tool, `iox_shop`, to the Oasis teammate.

Minimal MCP Streamable HTTP server, stateless, JSON responses (no SSE):
  POST /mcp/{token}  JSON-RPC: initialize, notifications/*, ping, tools/list, tools/call
  GET  /mcp/{token}  405 (no server-initiated stream; allowed by the spec)

Access control: Oasis connectors are added by URL with "no passwords or keys", so the URL
itself is the credential. {token} is a long random MCP_PATH_TOKEN compared in constant
time; a wrong token gets a plain 404 so the endpoint can't be discovered. Treat the full URL
like a password: anyone holding it can call the tool.
"""

from __future__ import annotations

import hmac
import logging
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from oasis_imessage.shop_flow import ShopFlow

logger = logging.getLogger(__name__)

SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
SERVER_INFO = {"name": "iox-shop", "version": "0.1.0"}

IOX_SHOP_TOOL: dict[str, Any] = {
    "name": "iox_shop",
    "description": (
        "Handle ONE message from a shopper in an iMessage conversation about the event's live offers. "
        "Call this for every shopper message (including 'CLAIM' and 'PASS', if they send them). "
        "Returns the exact reply to send back to the shopper: send it word for word, add nothing. "
        "Never state offers, prices, stock, deadlines, pickup details or links yourself."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "text": {"type": "string", "description": "The shopper's message, exactly as written."},
            "thread_id": {
                "type": "string",
                "description": "A stable ID for this conversation. Use the same value for every message in the same chat.",
            },
            "message_id": {"type": "string", "description": "This message's unique ID, if available (prevents double processing)."},
            "category": {"type": "string", "description": "Optional: what the shopper wants, e.g. 'print'."},
            "pickup_today": {"type": "boolean", "description": "Optional: shopper wants to pick up today."},
            "time": {"type": "string", "description": "Optional: when the shopper wants it."},
        },
        "required": ["text", "thread_id"],
    },
}


def _ok(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _err(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _tool_text(text: str, *, is_error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


class McpHandler:
    def __init__(self, shop: ShopFlow) -> None:
        self._shop = shop

    def handle(self, msg: Any) -> dict[str, Any] | None:
        """Handle one JSON-RPC message. Returns None for notifications."""
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
            return _err(msg.get("id") if isinstance(msg, dict) else None, -32600, "Invalid Request")
        method: str = msg["method"]
        req_id = msg.get("id")
        params = msg.get("params") or {}
        if "id" not in msg:  # notification (e.g. notifications/initialized): no response
            return None

        if method == "initialize":
            requested = params.get("protocolVersion")
            version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[0]
            return _ok(req_id, {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
                "instructions": "Call iox_shop for every shopper message and send its reply verbatim.",
            })
        if method == "ping":
            return _ok(req_id, {})
        if method == "tools/list":
            return _ok(req_id, {"tools": [IOX_SHOP_TOOL]})
        if method == "tools/call":
            return _ok(req_id, self._call_tool(params)) if params.get("name") == "iox_shop" else _err(req_id, -32602, "Unknown tool")
        return _err(req_id, -32601, "Method not found")

    def _call_tool(self, params: dict[str, Any]) -> dict[str, Any]:
        args = params.get("arguments") or {}
        text, thread_id = args.get("text"), args.get("thread_id")
        if not isinstance(text, str) or not isinstance(thread_id, str) or not thread_id.strip():
            return _tool_text("Missing 'text' or 'thread_id'.", is_error=True)
        message_id = args.get("message_id") if isinstance(args.get("message_id"), str) else None
        hints = {k: args[k] for k in ("category", "pickup_today", "time") if args.get(k) is not None}
        reply = self._shop.handle(text, thread_id=thread_id, delivery_id=message_id, hints=hints)
        return _tool_text(reply)


def add_mcp_routes(app: FastAPI, shop: ShopFlow, path_token: str) -> None:
    if len(path_token) < 24:
        raise ValueError("MCP_PATH_TOKEN must be at least 24 characters")
    handler = McpHandler(shop)

    def check(token: str) -> None:
        if not hmac.compare_digest(token.encode(), path_token.encode()):
            raise HTTPException(status_code=404, detail="Not Found")

    @app.post("/mcp/{token}")
    async def mcp_post(token: str, request: Request) -> Response:
        check(token)
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse(_err(None, -32700, "Parse error"), status_code=400)
        if isinstance(body, list):  # JSON-RPC batch (2025-03-26)
            out = [r for m in body if (r := handler.handle(m)) is not None]
            return JSONResponse(out) if out else Response(status_code=202)
        result = handler.handle(body)
        return JSONResponse(result) if result is not None else Response(status_code=202)

    @app.get("/mcp/{token}")
    def mcp_get(token: str) -> Response:
        check(token)
        return Response(status_code=405, headers={"Allow": "POST"})

    @app.delete("/mcp/{token}")
    def mcp_delete(token: str) -> Response:
        check(token)
        return Response(status_code=405, headers={"Allow": "POST"})
