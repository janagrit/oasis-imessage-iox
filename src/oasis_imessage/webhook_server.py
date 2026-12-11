"""FastAPI inbound server for Option A (event trigger webhook) and Option B (teammate tool)."""

from __future__ import annotations

import hmac
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from pydantic import BaseModel

from oasis_imessage.config import Settings
from oasis_imessage.echo_worker import EchoWorker
from oasis_imessage.models import NormalizedMessage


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


def create_app(worker: EchoWorker, settings: Settings) -> FastAPI:
    app = FastAPI(
        title="Oasis iMessage Integration (Phase 1 Echo)",
        version="0.1.0",
    )

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {
            "status": "ok",
            "org_id": worker.org_id,
            "inbound_mode": settings.inbound_mode,
            "reply_mode": settings.reply_mode,
        }

    @app.post("/inbound/oasis")
    async def inbound_oasis_webhook(
        request: Request,
        x_webhook_secret: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Option A: Oasis workflow event trigger posts a new-message payload here."""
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
        """Option B / FALLBACK: teammate-sends — Oasis teammate invokes registered HTTP tool."""
        _verify_webhook_secret(settings.webhook_secret, x_webhook_secret)
        room_id = body.room_id or settings.oasis_room_id or "teammate-tool-thread"

        if body.message_id:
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
                # FALLBACK: teammate-sends — teammate can relay `reply` directly to iMessage.
                "reply": reply or f"echo: {body.text.strip()}",
                "room_id": room_id,
            }

        # Stateless tool invocation when Oasis tool call omits message_id
        cleaned = body.text.strip()
        reply_text = f"echo: {cleaned}"
        return {
            "processed": True,
            # FALLBACK: teammate-sends
            "reply": reply_text,
            "room_id": room_id,
        }

    return app
