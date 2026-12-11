"""Run the IOX shopping tool server, or rehearse the conversation locally.

  python -m oasis_imessage.shop_server serve      # POST /tools/shop for the Oasis teammate
  python -m oasis_imessage.shop_server rehearse   # local, labeled rehearsal in the terminal
  python -m oasis_imessage.shop_server init-secrets  # fill missing secrets in .env (never printed)
  python -m oasis_imessage.shop_server probe     # send the 2 synthetic phrases to hosted IOX, sanitized report

With IOX_BASE_URL + IOX_SERVICE_KEY set, live IOX is used. Otherwise the mock IOX runs and
every reply is prefixed "(rehearsal, not live IOX)".
"""

from __future__ import annotations

import argparse
import logging
import secrets
import sys
from pathlib import Path

import uvicorn

from oasis_imessage.config import DEFAULT_ENV_PATH, Settings
from oasis_imessage.iox_client import DemoDiscoverIoxClient, HttpIoxClient, IoxApi, IoxError, MockIoxClient
from oasis_imessage.redaction import configure_safe_logging
from oasis_imessage.shop_flow import SessionStore, ShopFlow
from oasis_imessage.webhook_server import create_app

logger = logging.getLogger("oasis_imessage.shop_server")


def build_iox(settings: Settings) -> IoxApi:
    if settings.iox_is_live and settings.iox_api_style == "demo-discover":
        return DemoDiscoverIoxClient(
            settings.iox_base_url or "",
            settings.iox_service_key or "",
            discover_path=settings.iox_discover_path,
            event_tz=settings.iox_event_tz,
        )
    if settings.iox_is_live:
        return HttpIoxClient(
            settings.iox_base_url or "",
            settings.iox_service_key or "",
            match_path=settings.iox_match_path,
            claim_path=settings.iox_claim_path,
            offer_path=settings.iox_offer_path,
        )
    logger.warning("IOX_BASE_URL/IOX_SERVICE_KEY not set: using MOCK IOX. All replies are labeled rehearsal.")
    return MockIoxClient()


_GENERATED_SECRETS = ("OASIS_WEBHOOK_SECRET", "SHOP_ID_SALT", "MCP_PATH_TOKEN")


def init_secrets(env_path: Path = DEFAULT_ENV_PATH) -> list[str]:
    """Add random values for any missing/blank generated secrets to .env. Returns names added."""
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    present = {ln.split("=", 1)[0].strip(): ln.split("=", 1)[1].strip() for ln in lines if "=" in ln and not ln.lstrip().startswith("#")}
    added = []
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


EXPECTED_MATCH_ID = "ofr_HOMETOURDEMO1"


def probe(settings: Settings, iox: IoxApi) -> int:
    """Handler -> hosted IOX check with only the two synthetic phrases. Prints no tokens or raw bodies."""
    if iox.is_rehearsal:
        print("FAIL IOX_BASE_URL and IOX_SERVICE_KEY must both be set in .env (bearer via secure channel only)")
        return 1
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        flow = ShopFlow(iox, SessionStore(Path(tmp) / "probe.json"), id_salt="probe",
                        allowed_intents=("Home Tour", "ceramic mug"))
        ok = True
        for phrase, want in (("Home Tour", "match"), ("ceramic mug", "no_match")):
            reply = flow.handle(phrase, thread_id=f"probe-{phrase}")
            r = flow.last_result
            got = r.get("outcome") or r.get("error")
            line = f"{phrase!r}: outcome={got}" + (f" http_status={r['http_status']}" if r.get("http_status") else "")
            if want == "match":
                agree = r.get("offer_id") == EXPECTED_MATCH_ID
                line += f" offer_id={r.get('offer_id')} matches_expected={agree}"
                ok &= got == "match" and agree
            else:
                ok &= got == "no_match"
            print(("OK   " if got == want else "FAIL ") + line)
            print("     reply: " + reply.replace("\n", " / "))
    print("PASS handler -> IOX" if ok else "FAIL handler -> IOX (see above: auth = 401 reader bearer; bad_request = 400; test_failure = other status/JSON/network)")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="oasis_imessage.shop_server")
    parser.add_argument("command", choices=["serve", "rehearse", "init-secrets", "probe"])
    args = parser.parse_args(argv)

    if args.command == "init-secrets":
        added = init_secrets()
        print(f"Added to .env: {', '.join(added)}" if added else "All secrets already set in .env; nothing changed.")
        return 0

    try:
        settings = Settings.from_env()
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 1
    configure_safe_logging(secrets=settings.secrets)

    try:
        iox = build_iox(settings)
    except IoxError as exc:
        logger.error("Startup failed: %s", exc)
        return 1

    if args.command == "probe":
        return probe(settings, iox)

    if args.command == "rehearse":
        salt = settings.shop_id_salt or "local-rehearsal"
        flow = ShopFlow(iox, SessionStore(settings.shop_state_path.with_name("rehearsal_sessions.json")), id_salt=salt,
                        phase=settings.shop_phase)
        print("Local rehearsal. NOT live iMessage. Type a shopper message (Ctrl+D to quit).")
        for n, line in enumerate(sys.stdin, start=1):
            print(flow.handle(line.strip(), thread_id="local-rehearsal", delivery_id=f"local-{n}") + "\n")
        return 0

    if not settings.webhook_secret or not settings.shop_id_salt:
        logger.error("Set OASIS_WEBHOOK_SECRET (and optionally SHOP_ID_SALT) before serving /tools/shop")
        return 1
    if not settings.mcp_path_token:
        logger.warning("MCP_PATH_TOKEN not set: the custom-connector endpoint /mcp/... is disabled")
    flow = ShopFlow(iox, SessionStore(settings.shop_state_path), id_salt=settings.shop_id_salt,
                    session_ttl_sec=settings.shop_session_ttl_sec, phase=settings.shop_phase,
                    test_label=settings.shop_test_label, allowed_intents=settings.shop_allowed_intents)
    logger.info("Shop phase=%s (discovery = offer matching only; no claim, getOffer or Wallet)", settings.shop_phase)
    logger.info("Serving on port %d: POST /tools/shop%s", settings.port,
                " and POST /mcp/<MCP_PATH_TOKEN> (connector URL = public base + /mcp/ + token from .env)" if settings.mcp_path_token else "")
    # access_log=False: uvicorn's access log prints request paths, and the MCP path holds the secret token.
    uvicorn.run(create_app(None, settings, shop=flow), host="0.0.0.0", port=settings.port, access_log=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
