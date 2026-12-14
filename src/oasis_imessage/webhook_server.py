"""FastAPI server for Oasis inbound webhooks and the Moisha custom MCP connector."""

from __future__ import annotations

import hmac
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from pydantic import BaseModel

from oasis_imessage.config import Settings
from oasis_imessage.echo_worker import EchoWorker
from oasis_imessage.mcp_server import add_mcp_routes
from oasis_imessage.models import NormalizedMessage
from oasis_imessage.moisha_service import MoishaService


class ToolEchoRequest(BaseModel):
    text: str
    room_id: str | None = None
    message_id: str | None = None
    sender_id: str | None = None


def _verify_webhook_secret(expected: str | None, provided: str | None) -> None:
    if not expected:
        return
    if not provided or not hmac.compare_digest(expected, provided):
        raise HTTPException(status_code=401, detail="Invalid or missing X-Webhook-Secret")


def create_app(
    worker: EchoWorker | None,
    settings: Settings,
    moisha: MoishaService | None = None,
) -> FastAPI:
    app = FastAPI(
        title="Moisha + Oasis iMessage MCP Server",
        version="0.2.0",
    )

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {
            "status": "ok",
            "org_id": worker.org_id if worker else None,
            "moisha_mcp": bool(moisha is not None and settings.mcp_path_token),
            "inbound_mode": settings.inbound_mode,
            "reply_mode": settings.reply_mode,
        }

    @app.post("/inbound/oasis")
    async def inbound_oasis_webhook(
        request: Request,
        x_webhook_secret: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Oasis workflow event trigger webhook."""
        _verify_webhook_secret(settings.webhook_secret, x_webhook_secret)
        payload = await request.json()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=422, detail="Expected JSON object payload")

        norm = NormalizedMessage.from_raw(
            payload, fallback_room_id=settings.oasis_room_id
        )
        if norm is None:
            raise HTTPException(
                status_code=422,
                detail="Payload missing identifiable message id or room_id",
            )

        if worker is None:
            raise HTTPException(status_code=404, detail="Echo worker not enabled")
        reply = worker.handle_inbound(norm)
        return {
            "processed": reply is not None,
            "room_id": norm.room_id,
            "message_id": norm.message_id,
            "reply": reply,
        }

    @app.post("/tools/echo")
    def teammate_echo_tool(
        body: ToolEchoRequest,
        x_webhook_secret: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Direct HTTP tool fallback for testing round-trip delivery."""
        _verify_webhook_secret(settings.webhook_secret, x_webhook_secret)
        room_id = body.room_id or settings.oasis_room_id or "teammate-tool-thread"

        if body.message_id and worker is not None:
            synthetic = NormalizedMessage(
                message_id=body.message_id,
                room_id=room_id,
                text=body.text,
                sender_id=body.sender_id,
                sender_type="user",
                sender_handle=None,
                timestamp_raw=None,
                sort_ts=None,
                raw=body.model_dump(),
            )
            reply = worker.handle_inbound(synthetic)
            return {
                "processed": reply is not None,
                "reply": reply or f"echo: {body.text.strip()}",
                "room_id": room_id,
            }

        cleaned = body.text.strip()
        return {
            "processed": True,
            "reply": f"echo: {cleaned}",
            "room_id": room_id,
        }

    if moisha is not None and settings.mcp_path_token:
        add_mcp_routes(app, moisha, settings.mcp_path_token)

    return app
