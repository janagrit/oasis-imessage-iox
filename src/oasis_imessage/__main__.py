"""Entrypoint for running the Phase 1 Oasis iMessage Echo Worker.

Usage:
  uv run python -m oasis_imessage
"""

from __future__ import annotations

import logging
import sys

import uvicorn

from oasis_imessage.config import Settings
from oasis_imessage.echo_worker import EchoWorker
from oasis_imessage.oasis_client import OasisAuthError, OasisClient, OasisConfigError, OasisError
from oasis_imessage.redaction import configure_safe_logging
from oasis_imessage.state import ProcessedMessageStore
from oasis_imessage.webhook_server import create_app

logger = logging.getLogger("oasis_imessage.main")


def main() -> int:
    try:
        settings = Settings.from_env()
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 1

    configure_safe_logging(secrets=settings.secrets)

    try:
        client = OasisClient(
            settings.oasis_api_key,
            base_url=settings.oasis_base_url,
            message_field=settings.oasis_message_field,
        )
    except OasisConfigError as exc:
        logger.error("Startup failed: %s", exc)
        return 1

    store = ProcessedMessageStore(settings.state_path)
    worker = EchoWorker(client, settings, store)

    try:
        if settings.inbound_mode == "polling":
            worker.run_polling_loop()
        else:
            worker.startup()
            app = create_app(worker, settings)
            uvicorn.run(app, host="0.0.0.0", port=settings.port)
    except (OasisAuthError, OasisConfigError) as exc:
        logger.error("Fatal authentication/configuration error (no crash loop): %s", exc)
        return 1
    except OasisError as exc:
        logger.error("Oasis error on startup: %s", exc)
        return 1
    except KeyboardInterrupt:
        logger.info("Shutting down cleanly.")
    finally:
        client.close()

    return 0


if __name__ == "__main__":
    sys.exit(main())
