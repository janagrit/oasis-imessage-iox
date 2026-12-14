"""Remote MCP endpoint ("custom connector") exposing Moisha's tools to the Oasis teammate.

Minimal MCP Streamable HTTP server, stateless, JSON responses (no SSE):
  POST /mcp/{token}  JSON-RPC: initialize, notifications/*, ping, tools/list, tools/call
  GET  /mcp/{token}  405 (no server-initiated stream; allowed by the spec)

Access control: Oasis connectors can be attached by secret URL, so {token} is a random
`MCP_PATH_TOKEN` compared in constant time; a wrong token gets a plain 404 so the endpoint
cannot be discovered.
"""

from __future__ import annotations

import hmac
import logging
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from oasis_imessage.moisha_service import MoishaService, VALID_AMENITIES

logger = logging.getLogger(__name__)

SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
SERVER_INFO = {"name": "moisha-mcp", "version": "0.2.0"}

MOISHA_TOOLS: list[dict[str, Any]] = [
    {
        "name": "moisha_get_overview",
        "description": (
            "Get the host's registered US Airbnb property, primary comparable benchmark "
            "(average nightly rate, cheapest/most expensive comparable entire home, $ and % difference), "
            "pricing action state (aligned, opportunity, needs_attention, incomplete), and top comparable listings."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "moisha_register_property",
        "description": (
            "Register or update the host's US short-term rental property in Moisha. "
            "Supports live ingestion from a public Airbnb room URL (`https://www.airbnb.com/rooms/...`) "
            "or manual registration with `address_or_zip` + `bedrooms` + `nightly_price`. "
            "Non-US locations are automatically rejected."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "airbnb_url": {
                    "type": "string",
                    "description": "Public Airbnb listing URL (e.g. https://www.airbnb.com/rooms/31249608). Defaults to https://www.airbnb.com if omitted.",
                },
                "address_or_zip": {
                    "type": "string",
                    "description": "US street address, city/state, or 5-digit US ZIP code (e.g. '78704' or '1114 Florida Ave NE, Washington, DC 20002').",
                },
                "name": {"type": "string", "description": "Optional friendly title for the listing."},
                "bedrooms": {"type": "integer", "minimum": 0, "maximum": 20, "description": "Bedroom count (0 for studio)."},
                "nightly_price": {"type": "number", "description": "Host's current nightly rate in USD."},
                "property_type": {
                    "type": "string",
                    "enum": ["entire_home", "private_room", "shared_room", "studio"],
                    "description": "Property type (defaults to entire_home).",
                },
                "bathrooms": {"type": "number", "description": "Optional bathroom count (e.g. 2.5)."},
                "guest_capacity": {"type": "integer", "description": "Optional max guest capacity."},
                "amenities": {
                    "type": "array",
                    "items": {"type": "string", "enum": sorted(VALID_AMENITIES)},
                    "description": "Optional amenities list.",
                },
            },
        },
    },
    {
        "name": "moisha_update_my_price",
        "description": "Update the host's own current nightly rate (USD) and recalculate positioning vs. neighborhood comps.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "nightly_price": {"type": "number", "description": "New nightly price in USD (> 0)."},
            },
            "required": ["nightly_price"],
        },
    },
    {
        "name": "moisha_add_competitor",
        "description": (
            "Add one or more Airbnb competitor listings to monitor. Either pass `pasted_search_text` "
            "(copied from Airbnb search results) OR pass `name`, `nightly_price`, and `bedrooms` (plus optional `airbnb_url`). "
            "Moisha automatically classifies each listing into primary (exact bedroom match), secondary (±1 BR), "
            "or excluded (studios/rooms/other sizes)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Competitor listing title."},
                "nightly_price": {"type": "number", "description": "Competitor's current nightly price in USD."},
                "bedrooms": {"type": "integer", "minimum": 0, "maximum": 20, "description": "Bedroom count."},
                "property_type": {
                    "type": "string",
                    "enum": ["entire_home", "private_room", "shared_room", "studio"],
                    "description": "Competitor property type (defaults to entire_home).",
                },
                "airbnb_url": {"type": "string", "description": "Optional Airbnb room URL for this competitor."},
                "bathrooms": {"type": "number", "description": "Optional bathroom count."},
                "guest_capacity": {"type": "integer", "description": "Optional max guest count."},
                "location_note": {"type": "string", "description": "Optional distance/street note."},
                "pasted_search_text": {
                    "type": "string",
                    "description": "Optional raw text copied from an Airbnb search results page to bulk-import cards.",
                },
            },
        },
    },
    {
        "name": "moisha_check_prices",
        "description": (
            "Run a competitor rate check across monitored listings. Checks live Airbnb map prices when coordinates "
            "and room IDs exist, and/or records `observed_prices` (mapping competitor name/ID -> new USD nightly rate). "
            "Every rate move creates a permanent price-change event (`previous -> new`, `%` change)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "observed_prices": {
                    "type": "object",
                    "additionalProperties": {"type": "number"},
                    "description": "Optional map of competitor ID or name substring to newly observed nightly USD price.",
                },
            },
        },
    },
    {
        "name": "moisha_get_price_changes",
        "description": "Return the recent competitor price-change activity feed (`$previous -> $new`, `% change`, timestamp).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 25,
                    "description": "Max number of recent price changes to return (default 10).",
                },
            },
        },
    },
]

_TOOL_NAMES = frozenset(t["name"] for t in MOISHA_TOOLS)


def _ok(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _err(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _tool_text(text: str, *, is_error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


class McpHandler:
    def __init__(self, moisha: MoishaService) -> None:
        self._moisha = moisha

    def handle(self, msg: Any) -> dict[str, Any] | None:
        """Handle one JSON-RPC message. Returns None for notifications."""
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
            return _err(msg.get("id") if isinstance(msg, dict) else None, -32600, "Invalid Request")
        method: str = msg["method"]
        req_id = msg.get("id")
        params = msg.get("params") or {}
        if "id" not in msg:  # notification (e.g. notifications/initialized)
            return None

        if method == "initialize":
            requested = params.get("protocolVersion")
            version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[0]
            return _ok(
                req_id,
                {
                    "protocolVersion": version,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": SERVER_INFO,
                    "instructions": (
                        "Moisha short-term rental revenue & competitor-monitoring tools. "
                        "Never invent competitor rates or property details; report only values returned by Moisha tools."
                    ),
                },
            )
        if method == "ping":
            return _ok(req_id, {})
        if method == "tools/list":
            return _ok(req_id, {"tools": MOISHA_TOOLS})
        if method == "tools/call":
            name = params.get("name")
            if name not in _TOOL_NAMES:
                return _err(req_id, -32602, f"Unknown tool: {name!r}")
            return _ok(req_id, self._call_tool(str(name), params.get("arguments") or {}))
        return _err(req_id, -32601, "Method not found")

    def _call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(args, dict):
            return _tool_text("Tool arguments must be a JSON object.", is_error=True)

        if name == "moisha_get_overview":
            return _tool_text(self._moisha.format_overview_report())

        if name == "moisha_register_property":
            ok, reply = self._moisha.register_property(
                airbnb_url=str(args.get("airbnb_url") or "https://www.airbnb.com"),
                address_or_zip=args.get("address_or_zip"),
                name=args.get("name"),
                bedrooms=int(args["bedrooms"]) if args.get("bedrooms") is not None else None,
                nightly_price=round(float(args["nightly_price"])) if args.get("nightly_price") is not None else None,
                property_type=args.get("property_type") or "entire_home",
                bathrooms=float(args["bathrooms"]) if args.get("bathrooms") is not None else None,
                guest_capacity=int(args["guest_capacity"]) if args.get("guest_capacity") is not None else None,
                amenities=list(args["amenities"]) if isinstance(args.get("amenities"), list) else None,
            )
            return _tool_text(reply, is_error=not ok)

        if name == "moisha_update_my_price":
            raw_price = args.get("nightly_price")
            if not isinstance(raw_price, (int, float)):
                return _tool_text("Missing numeric 'nightly_price'.", is_error=True)
            ok, reply = self._moisha.update_my_price(raw_price)
            return _tool_text(reply, is_error=not ok)

        if name == "moisha_add_competitor":
            ok, reply = self._moisha.add_competitor(
                name=args.get("name"),
                nightly_price=float(args["nightly_price"]) if isinstance(args.get("nightly_price"), (int, float)) else None,
                bedrooms=int(args["bedrooms"]) if args.get("bedrooms") is not None else None,
                property_type=args.get("property_type") or "entire_home",
                airbnb_url=args.get("airbnb_url"),
                bathrooms=float(args["bathrooms"]) if args.get("bathrooms") is not None else None,
                guest_capacity=int(args["guest_capacity"]) if args.get("guest_capacity") is not None else None,
                location_note=args.get("location_note"),
                pasted_search_text=args.get("pasted_search_text"),
            )
            return _tool_text(reply, is_error=not ok)

        if name == "moisha_check_prices":
            obs = args.get("observed_prices")
            if obs is not None and not isinstance(obs, dict):
                return _tool_text("'observed_prices' must be an object mapping name/ID to price.", is_error=True)
            ok, reply = self._moisha.check_prices(observed_prices=obs)
            return _tool_text(reply, is_error=not ok)

        if name == "moisha_get_price_changes":
            limit = int(args["limit"]) if isinstance(args.get("limit"), int) else 10
            return _tool_text(self._moisha.format_price_changes_report(limit=limit))

        return _tool_text(f"Unhandled tool {name}", is_error=True)


def add_mcp_routes(app: FastAPI, moisha: MoishaService, path_token: str) -> None:
    if len(path_token) < 24:
        raise ValueError("MCP_PATH_TOKEN must be at least 24 characters")
    handler = McpHandler(moisha)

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
        if isinstance(body, list):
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
