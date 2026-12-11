"""Phase 1.1 Discovery CLI for inspecting Oasis org, teammates, rooms, triggers, and messages.

Usage examples:
  uv run python -m oasis_imessage.discover check
  uv run python -m oasis_imessage.discover watch --save-fixture
  uv run python -m oasis_imessage.discover watch --room <room_id> --inspect-latest --save-fixture
  uv run python -m oasis_imessage.discover reply --room <room_id> --text "echo: test"
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path
from typing import Any

import httpx

from oasis_imessage.config import PROJECT_ROOT, Settings
from oasis_imessage.models import NormalizedMessage
from oasis_imessage.oasis_client import (
    OasisClient,
    OasisError,
    OasisNotFoundError,
)
from oasis_imessage.redaction import configure_safe_logging, redact_payload

logger = logging.getLogger("oasis_imessage.discover")


def _dump_redacted(data: Any, secrets: tuple[str, ...]) -> str:
    return json.dumps(redact_payload(data, secrets=secrets), indent=2, sort_keys=True)


def _save_fixture(raw_msg: dict[str, Any], path: Path, secrets: tuple[str, ...]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    redacted = redact_payload(raw_msg, secrets=secrets)
    path.write_text(json.dumps(redacted, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    logger.info("Saved redacted raw message sample to %s", path)


def cmd_check(client: OasisClient, settings: Settings) -> int:
    org = client.get_organization()
    org_id = client.ensure_org_id()
    print(f"=== 1. Organization (/me/organization) ===")
    print(f"org_id: {org_id}")
    print(_dump_redacted(org, settings.secrets))

    print("\n=== 2. Teammates / Agents (/organizations/{org_id}/agents) ===")
    agents = client.list_agents()
    print(f"Found {len(agents)} teammate(s):")
    for agent in agents:
        aid = agent.get("id") or agent.get("agent_id")
        name = agent.get("name")
        print(f"  - id={aid} name={name!r}")
        if aid:
            try:
                detail = client.get_agent(str(aid))
                print("    detail:", _dump_redacted(detail, settings.secrets))
            except OasisError as exc:
                print(f"    detail error: {exc}")

    print("\n=== 3. Rooms (/organizations/{org_id}/rooms) ===")
    rooms = client.list_rooms()
    print(f"Found {len(rooms)} room(s):")
    for room in rooms:
        rid = room.get("id") or room.get("room_id")
        rname = room.get("name") or room.get("title")
        print(f"  - id={rid} name={rname!r} room_type={room.get('room_type')!r} mirror_kind={room.get('mirror_kind')!r}")
        print("    room summary:", _dump_redacted(room, settings.secrets))
        if rid:
            try:
                msgs = client.list_messages(str(rid))
                print(f"    messages count={len(msgs)}")
                if msgs:
                    print("    latest message sample:", _dump_redacted(msgs[0], settings.secrets))
            except OasisError as exc:
                print(f"    messages error: {exc}")

    print("\n=== 4. Schedules & Event Trigger Probe ===")
    try:
        schedules = client.list_schedules()
        print(f"Found {len(schedules)} schedule(s)/workflow(s):")
        for sched in schedules:
            print(" ", _dump_redacted(sched, settings.secrets))
    except OasisError as exc:
        print(f"GET /organizations/{org_id}/schedules -> {exc}")

    for probe_path in (
        f"/organizations/{org_id}/workflows",
        f"/organizations/{org_id}/workflow-trigger-types",
        "/workflow-trigger-types",
        "/openapi.json",
    ):
        try:
            res = client.request("GET", probe_path)
            if probe_path == "/openapi.json" and isinstance(res, dict):
                paths = sorted((res.get("paths") or {}).keys())
                print(f"REST probe {probe_path}: FOUND ({len(paths)} paths): {paths}")
            else:
                print(f"REST probe {probe_path}: FOUND")
                print(_dump_redacted(res, settings.secrets))
        except OasisNotFoundError:
            print(f"REST probe {probe_path}: 404")
        except OasisError as exc:
            print(f"REST probe {probe_path}: {exc}")

    print("\n=== 5. Oasis MCP Probe (https://mcp.joinoasis.com/mcp) ===")
    _probe_oasis_mcp(settings)

    return 0


def _probe_oasis_mcp(settings: Settings) -> None:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "X-API-Key": settings.oasis_api_key,
        "Authorization": f"Bearer {settings.oasis_api_key}",
    }
    try:
        with httpx.Client(timeout=10.0) as mcp:
            init_resp = mcp.post(
                "https://mcp.joinoasis.com/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "oasis-imessage-discover", "version": "0.1.0"},
                    },
                },
            )
            session_id = init_resp.headers.get("mcp-session-id")
            if session_id:
                headers["mcp-session-id"] = session_id
            print(f"MCP initialize -> status={init_resp.status_code}")

            tools_resp = mcp.post(
                "https://mcp.joinoasis.com/mcp",
                headers=headers,
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            )
            print(f"MCP tools/list -> status={tools_resp.status_code}")
            body_text = tools_resp.text[:4000]
            try:
                parsed = tools_resp.json()
                tools = ((parsed.get("result") or {}).get("tools")) or []
                tool_names = [t.get("name") for t in tools if isinstance(t, dict)]
                print(f"MCP tools ({len(tool_names)}): {tool_names}")
                if "list_workflow_trigger_types" in tool_names:
                    trig_resp = mcp.post(
                        "https://mcp.joinoasis.com/mcp",
                        headers=headers,
                        json={
                            "jsonrpc": "2.0",
                            "id": 3,
                            "method": "tools/call",
                            "params": {"name": "list_workflow_trigger_types", "arguments": {}},
                        },
                    )
                    print("MCP list_workflow_trigger_types ->", _dump_redacted(trig_resp.json(), settings.secrets)[:3000])
            except Exception:
                print("MCP raw preview:", body_text[:1500])
    except Exception as exc:
        print(f"MCP probe failed: {exc}")


def cmd_watch(
    client: OasisClient,
    settings: Settings,
    *,
    room_id: str | None,
    duration_sec: float,
    interval_sec: float,
    inspect_latest: bool,
    fixture_path: Path | None,
) -> int:
    client.ensure_org_id()

    def target_rooms() -> list[str]:
        if room_id:
            return [room_id]
        if settings.oasis_room_id:
            return [settings.oasis_room_id]
        rooms = client.list_rooms()
        return [
            str(r.get("id") or r.get("room_id"))
            for r in rooms
            if r.get("id") or r.get("room_id")
        ]

    seen_ids: set[str] = set()
    initial_rooms = target_rooms()
    print(f"Initial room set ({len(initial_rooms)}): {initial_rooms}")

    for rid in initial_rooms:
        msgs = client.list_messages(rid)
        if inspect_latest and msgs:
            sample_raw = msgs[0]
            norm = NormalizedMessage.from_raw(sample_raw, fallback_room_id=rid)
            print(f"\nLatest existing message in room {rid} (keys={sorted(sample_raw.keys())}):")
            print(_dump_redacted(sample_raw, settings.secrets))
            if norm:
                print(
                    f"Normalized -> id={norm.message_id} sender_id={norm.sender_id} "
                    f"sender_type={norm.sender_type} text={norm.text!r}"
                )
            if fixture_path:
                _save_fixture(sample_raw, fixture_path, settings.secrets)
                fixture_path = None
        for raw in msgs:
            norm = NormalizedMessage.from_raw(raw, fallback_room_id=rid)
            if norm:
                seen_ids.add(norm.message_id)

    if duration_sec <= 0:
        return 0

    print(
        f"\nWatching for new inbound messages for {duration_sec:.0f}s "
        f"(send a test iMessage from your iPhone now)..."
    )
    deadline = time.monotonic() + duration_sec
    while time.monotonic() < deadline:
        for rid in target_rooms():
            msgs = client.list_messages(rid)
            for raw in msgs:
                norm = NormalizedMessage.from_raw(raw, fallback_room_id=rid)
                if not norm or norm.message_id in seen_ids:
                    continue
                seen_ids.add(norm.message_id)
                print(f"\n[NEW MESSAGE] room_id={rid} keys={sorted(raw.keys())}")
                print(_dump_redacted(raw, settings.secrets))
                if fixture_path:
                    _save_fixture(raw, fixture_path, settings.secrets)
                    return 0
        time.sleep(interval_sec)

    print("Watch window finished.")
    return 0


def cmd_reply(client: OasisClient, settings: Settings, *, room_id: str, text: str) -> int:
    client.ensure_org_id()
    created = client.post_message(room_id, text)
    print(f"Posted message to room {room_id}. Check your iPhone thread for delivery!")
    print(_dump_redacted(created, settings.secrets))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Oasis Phase 1.1 Discovery Probe")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("check", help="Inspect organization, teammates, rooms, and schedules")

    watch_p = sub.add_parser("watch", help="Watch rooms for an inbound iMessage and save fixture")
    watch_p.add_argument("--room", help="Specific room_id to watch (defaults to all rooms)")
    watch_p.add_argument("--duration", type=float, default=60.0, help="Seconds to watch (0 to only snapshot)")
    watch_p.add_argument("--interval", type=float, default=2.0, help="Poll interval in seconds")
    watch_p.add_argument(
        "--inspect-latest",
        action="store_true",
        help="Also print/export the most recent existing message immediately",
    )
    watch_p.add_argument(
        "--save-fixture",
        nargs="?",
        const=str(PROJECT_ROOT / "fixtures" / "inbound_message.json"),
        default=None,
        help="Save first observed message (redacted) to fixtures/inbound_message.json",
    )

    reply_p = sub.add_parser("reply", help="Test POST /rooms/{room_id}/messages delivery to iMessage")
    reply_p.add_argument("--room", required=True, help="Target room_id")
    reply_p.add_argument("--text", default="echo: discovery test", help="Message text to post")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = Settings.from_env()
    configure_safe_logging(secrets=settings.secrets)

    try:
        with OasisClient(
            settings.oasis_api_key,
            base_url=settings.oasis_base_url,
            message_field=settings.oasis_message_field,
        ) as client:
            if args.command == "check":
                return cmd_check(client, settings)
            if args.command == "watch":
                fixture = Path(args.save_fixture) if args.save_fixture else None
                return cmd_watch(
                    client,
                    settings,
                    room_id=args.room,
                    duration_sec=args.duration,
                    interval_sec=args.interval,
                    inspect_latest=args.inspect_latest,
                    fixture_path=fixture,
                )
            if args.command == "reply":
                return cmd_reply(client, settings, room_id=args.room, text=args.text)
    except OasisError as exc:
        logger.error("Discovery failed: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
