"""Environment-driven settings for Oasis + Moisha iMessage integration."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv

InboundMode = Literal["polling", "webhook", "teammate-tool"]
ReplyMode = Literal["rest-room", "teammate-sends"]

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OASIS_BASE_URL = "https://api.joinoasis.com/api/v1"
DEFAULT_ENV_PATH = PROJECT_ROOT / ".env"
DEFAULT_STATE_PATH = PROJECT_ROOT / ".state" / "processed_messages.json"
DEFAULT_MOISHA_STATE_PATH = PROJECT_ROOT / ".state" / "moisha_state.json"

_VALID_INBOUND_MODES: frozenset[str] = frozenset({"polling", "webhook", "teammate-tool"})
_VALID_REPLY_MODES: frozenset[str] = frozenset({"rest-room", "teammate-sends"})


@dataclass(frozen=True)
class Settings:
    oasis_api_key: str = field(repr=False, default="")
    oasis_base_url: str = DEFAULT_OASIS_BASE_URL
    oasis_room_id: str | None = None
    oasis_agent_id: str | None = None
    oasis_self_sender_ids: frozenset[str] = field(default_factory=frozenset)
    oasis_message_field: str = "content"
    inbound_mode: InboundMode = "polling"
    reply_mode: ReplyMode = "rest-room"
    poll_interval_sec: float = 2.5
    state_path: Path = DEFAULT_STATE_PATH
    moisha_state_path: Path = DEFAULT_MOISHA_STATE_PATH
    webhook_secret: str | None = field(repr=False, default=None)
    mcp_path_token: str | None = field(repr=False, default=None)
    port: int = 8080

    @property
    def secrets(self) -> tuple[str, ...]:
        items: list[str] = []
        if self.oasis_api_key:
            items.append(self.oasis_api_key)
        if self.webhook_secret:
            items.append(self.webhook_secret)
        if self.mcp_path_token:
            items.append(self.mcp_path_token)
        return tuple(items)

    @classmethod
    def from_env(cls, env_file: str | Path | None = None) -> Settings:
        candidate_env = Path(env_file) if env_file is not None else (
            Path(".env") if Path(".env").exists() else DEFAULT_ENV_PATH
        )
        if candidate_env.exists():
            load_dotenv(dotenv_path=candidate_env, override=False)

        api_key = os.getenv("OASIS_API_KEY", "").strip()
        base_url = (
            os.getenv("OASIS_BASE_URL", "").strip() or DEFAULT_OASIS_BASE_URL
        ).rstrip("/")
        room_id = os.getenv("OASIS_ROOM_ID", "").strip() or None
        agent_id = os.getenv("OASIS_AGENT_ID", "").strip() or None

        raw_self_ids = os.getenv("OASIS_SELF_SENDER_IDS", "").strip()
        self_ids = frozenset(
            part.strip() for part in raw_self_ids.split(",") if part.strip()
        )
        if agent_id:
            self_ids = self_ids | {agent_id}

        message_field = os.getenv("OASIS_MESSAGE_FIELD", "").strip() or "content"

        inbound_raw = (os.getenv("OASIS_INBOUND_MODE", "").strip() or "polling").lower()
        if inbound_raw not in _VALID_INBOUND_MODES:
            raise ValueError(
                f"Invalid OASIS_INBOUND_MODE={inbound_raw!r}; expected one of {sorted(_VALID_INBOUND_MODES)}"
            )

        reply_raw = (os.getenv("OASIS_REPLY_MODE", "").strip() or "rest-room").lower()
        if reply_raw not in _VALID_REPLY_MODES:
            raise ValueError(
                f"Invalid OASIS_REPLY_MODE={reply_raw!r}; expected one of {sorted(_VALID_REPLY_MODES)}"
            )

        poll_raw = os.getenv("OASIS_POLL_INTERVAL_SEC", "").strip()
        poll_interval = float(poll_raw) if poll_raw else 2.5
        if poll_interval <= 0:
            raise ValueError("OASIS_POLL_INTERVAL_SEC must be positive")

        state_raw = os.getenv("OASIS_STATE_PATH", "").strip()
        state_path = Path(state_raw) if state_raw else DEFAULT_STATE_PATH

        moisha_state_raw = os.getenv("MOISHA_STATE_PATH", "").strip()
        moisha_state_path = Path(moisha_state_raw) if moisha_state_raw else DEFAULT_MOISHA_STATE_PATH

        webhook_secret = os.getenv("OASIS_WEBHOOK_SECRET", "").strip() or None
        mcp_path_token = os.getenv("MCP_PATH_TOKEN", "").strip() or None
        port_raw = os.getenv("PORT", "").strip()
        port = int(port_raw) if port_raw else 8080

        return cls(
            oasis_api_key=api_key,
            oasis_base_url=base_url,
            oasis_room_id=room_id,
            oasis_agent_id=agent_id,
            oasis_self_sender_ids=self_ids,
            oasis_message_field=message_field,
            inbound_mode=inbound_raw,  # type: ignore[arg-type]
            reply_mode=reply_raw,  # type: ignore[arg-type]
            poll_interval_sec=poll_interval,
            state_path=state_path,
            moisha_state_path=moisha_state_path,
            webhook_secret=webhook_secret,
            mcp_path_token=mcp_path_token,
            port=port,
        )
