"""CLI for running the Moisha MCP server and syncing the Moisha teammate on Oasis.

Usage:
  .venv/bin/python -m oasis_imessage.moisha_server init-secrets  # ensure webhook & MCP secrets in .env
  .venv/bin/python -m oasis_imessage.moisha_server seed-demo     # seed DC 20002 3BR demo state
  .venv/bin/python -m oasis_imessage.moisha_server status        # print current market overview
  .venv/bin/python -m oasis_imessage.moisha_server sync-agent    # create or update 'Moisha' agent in Oasis
  .venv/bin/python -m oasis_imessage.moisha_server serve         # serve POST /mcp/<MCP_PATH_TOKEN>
"""

from __future__ import annotations

import argparse
import logging
import re
import secrets
import sys
from pathlib import Path
from typing import Any

import uvicorn

from oasis_imessage.config import DEFAULT_ENV_PATH, PROJECT_ROOT, Settings
from oasis_imessage.moisha_service import MoishaService
from oasis_imessage.oasis_client import OasisClient, OasisError
from oasis_imessage.redaction import configure_safe_logging
from oasis_imessage.webhook_server import create_app

logger = logging.getLogger("oasis_imessage.moisha_server")

PROMPT_PATH = PROJECT_ROOT / "docs" / "moisha_agent_prompt.md"
_GENERATED_SECRETS = ("OASIS_WEBHOOK_SECRET", "MCP_PATH_TOKEN")

MOISHA_AGENT_NAME = "Moisha"
MOISHA_AGENT_ROLE = "Short-term rental revenue & pricing advisor"
MOISHA_AGENT_DESCRIPTION = (
    "AI-powered Airbnb competitor-monitoring and nightly pricing advisor for US short-term rentals."
)


def load_moisha_prompt(prompt_path: Path = PROMPT_PATH) -> str:
    text = prompt_path.read_text(encoding="utf-8").strip()
    # Strip markdown H1 header line if present so system_prompt starts cleanly
    lines = text.splitlines()
    if lines and lines[0].startswith("# "):
        text = "\n".join(lines[1:]).strip()
    return text


def init_secrets(env_path: Path = DEFAULT_ENV_PATH) -> list[str]:
    """Add random values for any missing/blank generated secrets to .env. Returns names added."""
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    present = {
        ln.split("=", 1)[0].strip(): ln.split("=", 1)[1].strip()
        for ln in lines
        if "=" in ln and not ln.lstrip().startswith("#")
    }
    added: list[str] = []
    for name in _GENERATED_SECRETS:
        if present.get(name):
            continue
        value = secrets.token_urlsafe(32)
        lines = [ln for ln in lines if ln.split("=", 1)[0].strip() != name]
        lines.append(f"{name}={value}")
        added.append(name)
    if added:
        env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        env_path.chmod(0o600)
    return added


def _upsert_env_var(env_path: Path, key: str, value: str) -> None:
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    replaced = False
    out: list[str] = []
    for ln in lines:
        if re.match(rf"^\s*{re.escape(key)}\s*=", ln):
            out.append(f"{key}={value}")
            replaced = True
        else:
            out.append(ln)
    if not replaced:
        out.append(f"{key}={value}")
    env_path.write_text("\n".join(out).rstrip() + "\n", encoding="utf-8")
    env_path.chmod(0o600)


def sync_moisha_agent(
    client: OasisClient,
    *,
    env_path: Path = DEFAULT_ENV_PATH,
    prompt_path: Path = PROMPT_PATH,
) -> dict[str, Any]:
    """Create or update the 'Moisha' agent in Oasis and record OASIS_AGENT_ID in .env."""
    org_id = client.ensure_org_id()
    system_prompt = load_moisha_prompt(prompt_path)
    agents = client.list_agents()

    existing = next(
        (
            a
            for a in agents
            if str(a.get("name") or "").strip().lower() == MOISHA_AGENT_NAME.lower()
        ),
        None,
    )

    payload = {
        "name": MOISHA_AGENT_NAME,
        "agent_role": MOISHA_AGENT_ROLE,
        "description": MOISHA_AGENT_DESCRIPTION,
        "system_prompt": system_prompt,
    }

    if existing:
        agent_id = str(existing.get("agent_id") or existing.get("id"))
        updated = client.request("PUT", f"/agents/{agent_id}", json_body=payload)
        action = "updated"
    else:
        created: Any = None
        last_err: Exception | None = None
        for path in (f"/organizations/{org_id}/agents", "/agents"):
            try:
                created = client.request("POST", path, json_body=payload)
                break
            except OasisError as exc:
                last_err = exc
        if created is None:
            raise last_err or OasisError("Failed to create Moisha agent")
        data = created.get("agent") if isinstance(created, dict) and isinstance(created.get("agent"), dict) else created
        agent_id = str((data or {}).get("agent_id") or (data or {}).get("id") or "")
        updated = data
        action = "created"

    if agent_id and env_path.exists():
        _upsert_env_var(env_path, "OASIS_AGENT_ID", agent_id)

    return {"action": action, "agent_id": agent_id, "org_id": org_id, "agent": updated}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="oasis_imessage.moisha_server")
    parser.add_argument(
        "command",
        choices=["serve", "init-secrets", "seed-demo", "status", "sync-agent"],
    )
    args = parser.parse_args(argv)

    if args.command == "init-secrets":
        added = init_secrets()
        print(
            f"Added to .env: {', '.join(added)}"
            if added
            else "All secrets already set in .env; nothing changed."
        )
        return 0

    try:
        settings = Settings.from_env()
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 1
    configure_safe_logging(secrets=settings.secrets)

    service = MoishaService(settings.moisha_state_path)

    if args.command == "seed-demo":
        st = service.seed_demo_state()
        print(f"Seeded Moisha demo dataset into {service.state_path}:\n")
        print(service.format_overview_report(st))
        return 0

    if args.command == "status":
        print(service.format_overview_report())
        return 0

    if args.command == "sync-agent":
        try:
            with OasisClient(settings.oasis_api_key, base_url=settings.oasis_base_url) as client:
                res = sync_moisha_agent(client)
                print(
                    f"Moisha agent {res['action']} in Oasis! "
                    f"agent_id={res['agent_id']} (saved to OASIS_AGENT_ID in .env)"
                )
                print(
                    "Next in Oasis UI (https://joinoasis.com/agents/): "
                    "open 'Moisha' -> Messaging -> iMessage to attach your iMessage number."
                )
                return 0
        except OasisError as exc:
            logger.error("Failed to sync Moisha agent on Oasis: %s", exc)
            return 1

    if not settings.mcp_path_token:
        logger.error("MCP_PATH_TOKEN is not set in .env. Run `moisha_server init-secrets` first.")
        return 1

    logger.info(
        "Serving Moisha MCP on port %d: POST /mcp/<MCP_PATH_TOKEN> (state=%s)",
        settings.port,
        settings.moisha_state_path,
    )
    # access_log=False prevents Uvicorn from logging the secret MCP_PATH_TOKEN in request paths
    uvicorn.run(
        create_app(None, settings, moisha=service),
        host="0.0.0.0",
        port=settings.port,
        access_log=False,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
