"""Check IOX's hosted MCP connector the way the Oasis teammate will use it, before testing on a phone.

  python -m oasis_imessage.iox_mcp_check                       # list tools only
  python -m oasis_imessage.iox_mcp_check --ask "I'm looking for a print I can pick up here today"
  python -m oasis_imessage.iox_mcp_check --tool <name> --ask "..." --expect "Offer title from dashboard"

Reads IOX_MCP_URL (required) and IOX_MCP_TOKEN (optional bearer, if IOX issues one) from .env/env.
Discovery only: it calls whichever tool you point it at with a sample request. It never sends
phone numbers and never calls claim/wallet tools (refused by name).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from typing import Any

import httpx
from dotenv import load_dotenv

from oasis_imessage.config import DEFAULT_ENV_PATH
from oasis_imessage.redaction import redact_text

PROTOCOL_VERSION = "2025-06-18"
_FORBIDDEN_TOOL_WORDS = ("claim", "wallet", "pass", "redeem", "checkout", "pay")


class McpCheckError(RuntimeError):
    pass


class McpClient:
    """Minimal MCP Streamable HTTP client: handles JSON or SSE replies and Mcp-Session-Id."""

    def __init__(self, url: str, token: str | None = None, *, transport: httpx.BaseTransport | None = None) -> None:
        headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._url = url
        self._http = httpx.Client(headers=headers, timeout=20.0, transport=transport, follow_redirects=False)
        self._session_id: str | None = None
        self._next_id = 1

    def close(self) -> None:
        self._http.close()

    def _post(self, payload: dict[str, Any]) -> httpx.Response:
        headers = {"Mcp-Session-Id": self._session_id} if self._session_id else {}
        if self._session_id:
            headers["MCP-Protocol-Version"] = PROTOCOL_VERSION
        try:
            return self._http.post(self._url, json=payload, headers=headers)
        except httpx.HTTPError as exc:
            raise McpCheckError(f"Could not reach the MCP URL: {type(exc).__name__}") from None

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        req_id = self._next_id
        self._next_id += 1
        resp = self._post({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}})
        if resp.status_code in (401, 403):
            raise McpCheckError(f"{method}: HTTP {resp.status_code}. The connector needs auth (token or OAuth sign-in)")
        if resp.status_code >= 400:
            raise McpCheckError(f"{method}: HTTP {resp.status_code}")
        if sid := resp.headers.get("mcp-session-id"):
            self._session_id = sid
        msg = _parse_response(resp, req_id)
        if "error" in msg:
            raise McpCheckError(f"{method}: JSON-RPC error {msg['error'].get('code')}: {msg['error'].get('message')}")
        return msg.get("result") or {}

    def notify(self, method: str) -> None:
        self._post({"jsonrpc": "2.0", "method": method})


def _parse_response(resp: httpx.Response, req_id: int) -> dict[str, Any]:
    ctype = resp.headers.get("content-type", "")
    if "text/event-stream" in ctype:
        for block in resp.text.split("\n\n"):
            data = "\n".join(line[5:].lstrip() for line in block.splitlines() if line.startswith("data:"))
            if not data:
                continue
            msg = json.loads(data)
            if isinstance(msg, dict) and msg.get("id") == req_id:
                return msg
        raise McpCheckError("SSE stream ended without a response")
    try:
        msg = resp.json()
    except ValueError:
        raise McpCheckError(f"Non-JSON reply (content-type {ctype or 'none'})") from None
    if isinstance(msg, list):
        msg = next((m for m in msg if isinstance(m, dict) and m.get("id") == req_id), {})
    if not isinstance(msg, dict):
        raise McpCheckError("Unexpected reply shape")
    return msg


def _tool_text(result: dict[str, Any]) -> str:
    parts = [c.get("text", "") for c in result.get("content", []) if isinstance(c, dict) and c.get("type") == "text"]
    if not parts and "structuredContent" in result:
        parts = [json.dumps(result["structuredContent"], indent=2)]
    return "\n".join(parts)


def pick_text_arg(schema: dict[str, Any]) -> str | None:
    """Guess which argument carries the shopper's request (a common name, or the first required string)."""
    props = schema.get("properties") or {}
    for name in ("query", "text", "message", "request", "intent", "prompt", "q"):
        if props.get(name, {}).get("type") == "string":
            return name
    for name in schema.get("required") or []:
        if props.get(name, {}).get("type") == "string":
            return name
    return None


def run_check(
    client: McpClient,
    *,
    tool: str | None,
    ask: str | None,
    expect: str | None,
    out: Any = sys.stdout,
) -> int:
    init = client.request("initialize", {
        "protocolVersion": PROTOCOL_VERSION,
        "capabilities": {},
        "clientInfo": {"name": "iox-mcp-check", "version": "0.1.0"},
    })
    client.notify("notifications/initialized")
    info = init.get("serverInfo") or {}
    print(f"OK  Connected: {info.get('name', '?')} {info.get('version', '')} (protocol {init.get('protocolVersion')})", file=out)

    tools = client.request("tools/list").get("tools") or []
    print(f"OK  {len(tools)} tool(s):", file=out)
    for t in tools:
        print(f"    - {t.get('name')}: {(t.get('description') or '').strip()[:140]}", file=out)
    if not ask:
        return 0

    chosen = next((t for t in tools if t.get("name") == tool), None) if tool else (tools[0] if len(tools) == 1 else None)
    if chosen is None:
        print("FAIL Pick the discovery tool with --tool <name>", file=out)
        return 2
    name = str(chosen.get("name"))
    if any(w in name.lower() for w in _FORBIDDEN_TOOL_WORDS):
        print(f"FAIL Refusing to call {name!r}: this check is discovery only (no claim/wallet)", file=out)
        return 2
    schema = chosen.get("inputSchema") or {}
    arg = pick_text_arg(schema)
    if arg is None:
        print(f"FAIL Can't tell which argument takes the request. Schema: {json.dumps(schema)[:400]}", file=out)
        return 2

    safe_ask = redact_text(ask)  # never send phone numbers to IOX
    print(f"->  Calling {name}({arg}={safe_ask!r})", file=out)
    result = client.request("tools/call", {"name": name, "arguments": {arg: safe_ask}})
    text = _tool_text(result)
    print("<-  Reply:\n" + "\n".join("    " + ln for ln in text.splitlines()), file=out)
    if result.get("isError"):
        print("FAIL Tool reported an error", file=out)
        return 1
    if expect:
        if re.search(re.escape(expect), text, re.IGNORECASE):
            print(f"OK  Found expected offer text: {expect!r}", file=out)
        else:
            print(f"FAIL Expected offer text not found: {expect!r}", file=out)
            return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="oasis_imessage.iox_mcp_check")
    parser.add_argument("--tool", help="Discovery tool name (defaults to the only tool, if there is one)")
    parser.add_argument("--ask", help="Sample shopper request to send")
    parser.add_argument("--expect", help="Text that must appear in the reply, e.g. the dashboard offer title")
    args = parser.parse_args(argv)

    if DEFAULT_ENV_PATH.exists():
        load_dotenv(DEFAULT_ENV_PATH, override=False)
    url = os.getenv("IOX_MCP_URL", "").strip()
    token = os.getenv("IOX_MCP_TOKEN", "").strip() or None
    if not url.startswith("https://"):
        print("Set IOX_MCP_URL=https://... in .env (the hosted MCP URL from IOX)", file=sys.stderr)
        return 1

    client = McpClient(url, token)
    try:
        return run_check(client, tool=args.tool, ask=args.ask, expect=args.expect)
    except McpCheckError as exc:
        print(f"FAIL {redact_text(str(exc), [token] if token else [])}", file=sys.stderr)
        return 1
    finally:
        client.close()


if __name__ == "__main__":
    sys.exit(main())
