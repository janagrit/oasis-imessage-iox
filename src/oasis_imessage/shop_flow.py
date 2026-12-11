"""Shopper conversation: Discover -> Review -> Claim -> pass link, rendered only from IOX data.

Called once per inbound iMessage (via the Oasis teammate tool). Returns the exact reply
text the teammate must send back in the same thread.

Guarantees:
- Every offer detail in a reply comes from an IOX response; nothing is invented.
- CLAIM binds to the exact offer_id + version last shown in *this* thread.
- One idempotency key per (thread, offer, version): double-sent CLAIMs or retried
  deliveries can never create a second claim (IOX dedupes on the key; we also short-circuit).
- Duplicate delivery ids return the cached reply without calling IOX again.
- No raw message text or phone handles are stored or logged; thread/delivery ids are HMAC'd.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from oasis_imessage.iox_client import ClaimResult, IoxApi, IoxAuthError, IoxBadRequestError, IoxError, Offer
from oasis_imessage.redaction import redact_text

logger = logging.getLogger(__name__)

REHEARSAL_PREFIX = "(rehearsal, not live IOX) "
LIVE_TEST_PREFIX = "(IOX demo) "
PHASES = ("discovery", "full")
MSG_CLAIM_NOT_YET = "Claiming isn't available yet. This is a test of offer discovery only."
_CLAIM_RE = re.compile(r"^\s*claim\s*(?:#?\s*1)?\s*[.!]*\s*$", re.IGNORECASE)
_PASS_RE = re.compile(r"^\s*(pass|wallet|link)\s*[.!?]*\s*$", re.IGNORECASE)

MSG_IOX_DOWN = "Sorry, I can't reach the offers system right now. Please try again in a minute."
MAX_INTENT_CHARS = 250
MSG_SHORT_PHRASE = "Please send a short request (up to 250 characters) so I can check for offers."
MSG_IOX_AUTH = "Sorry, the offers system didn't accept our access just now, so I couldn't check for offers."
MSG_NOTHING_TO_CLAIM = "There's no active offer to claim yet. Tell me what you're looking for and I'll check."
MSG_SESSION_EXPIRED = "That offer list expired. Send your request again and I'll check what's live now."
_STATE_MESSAGES = {
    "expired": "Sorry, that offer has expired, so no claim was made.",
    "sold_out": "Sorry, that offer just sold out, so no claim was made.",
    "closed": "Sorry, that offer is closed now, so no claim was made.",
    "stale": "That offer changed since I showed it, so no claim was made.",
}


@dataclass
class Session:
    offer_id: str
    offer_version: str
    shown_at: float
    claim_id: str | None = None
    claim_status: str | None = None


class SessionStore:
    """Small JSON-backed store keyed by HMAC'd ids. Thread-safe via the caller's lock."""

    def __init__(self, path: Path, *, max_deliveries: int = 5000) -> None:
        self._path = path
        self._max_deliveries = max_deliveries
        self.sessions: dict[str, Session] = {}
        self.deliveries: dict[str, dict[str, Any]] = {}
        if path.exists():
            raw = json.loads(path.read_text(encoding="utf-8"))
            for k, v in (raw.get("sessions") or {}).items():
                self.sessions[k] = Session(**v)
            self.deliveries = dict(raw.get("deliveries") or {})

    def save(self) -> None:
        if len(self.deliveries) > self._max_deliveries:
            newest = sorted(self.deliveries.items(), key=lambda kv: kv[1].get("at", 0))[-self._max_deliveries :]
            self.deliveries = dict(newest)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        payload = {"sessions": {k: asdict(v) for k, v in self.sessions.items()}, "deliveries": self.deliveries}
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, self._path)


class ShopFlow:
    def __init__(
        self,
        iox: IoxApi,
        store: SessionStore,
        *,
        id_salt: str,
        session_ttl_sec: float = 1800.0,
        clock: Any = time.time,
        phase: str = "discovery",
        test_label: bool = True,
        allowed_intents: tuple[str, ...] | None = None,
    ) -> None:
        """phase="discovery" (IOX milestone 1): matchIntent only. No getOffer, CLAIM or Wallet calls.
        phase="full": Discover -> Review -> Claim -> pass link."""
        if phase not in PHASES:
            raise ValueError(f"phase must be one of {PHASES}")
        self._phase = phase
        self._test_label = test_label
        # Test mode: only these exact synthetic phrases may be sent to IOX (no real shopper text).
        self._allowed = {_norm(p): p for p in allowed_intents} if allowed_intents else None
        self.last_result: dict[str, Any] = {}
        if not id_salt:
            raise ValueError("ShopFlow needs a non-empty id_salt (SHOP_ID_SALT or OASIS_WEBHOOK_SECRET)")
        self._iox = iox
        self._store = store
        self._salt = id_salt.encode("utf-8")
        self._ttl = session_ttl_sec
        self._clock = clock
        self._lock = threading.Lock()

    # ---- public -------------------------------------------------------------------------
    def handle(
        self,
        text: str,
        *,
        thread_id: str,
        delivery_id: str | None = None,
        hints: dict[str, Any] | None = None,
    ) -> str:
        with self._lock:
            dkey = self._hash("delivery", delivery_id) if delivery_id else None
            if dkey and dkey in self._store.deliveries:
                logger.info("Duplicate delivery ignored; returning cached reply")
                return self._store.deliveries[dkey]["reply"]

            tkey = self._hash("thread", thread_id)
            reply = self._route(text or "", tkey, hints or {})
            if self._iox.is_rehearsal:
                reply = REHEARSAL_PREFIX + reply
            elif self._test_label:
                reply = LIVE_TEST_PREFIX + reply
            if dkey:
                self._store.deliveries[dkey] = {"reply": reply, "at": self._clock()}
            self._store.save()
            return reply

    # ---- routing ------------------------------------------------------------------------
    def _route(self, text: str, tkey: str, hints: dict[str, Any]) -> str:
        if self._phase == "discovery":
            if _CLAIM_RE.match(text) or _PASS_RE.match(text):
                return MSG_CLAIM_NOT_YET
            return self._discover(text, tkey, hints)
        if _CLAIM_RE.match(text):
            return self._claim(tkey)
        if _PASS_RE.match(text) and tkey in self._store.sessions and self._store.sessions[tkey].claim_id:
            return self._claim(tkey)  # idempotent re-check: returns the pass link once IOX has it
        return self._discover(text, tkey, hints)

    def _discover(self, text: str, tkey: str, hints: dict[str, Any]) -> str:
        if self._allowed is not None:
            phrase = self._allowed.get(_norm(text))
            if phrase is None:
                self.last_result = {"sent_to_iox": False}
                logger.info("Message not in the test phrase allowlist; not sent to IOX")
                return "This test only checks these phrases: " + ", ".join(self._allowed.values()) + "."
            text, hints = phrase, {}
        if not text.strip() or len(text) > MAX_INTENT_CHARS:
            self.last_result = {"sent_to_iox": False, "error": "intent_length"}
            return MSG_SHORT_PHRASE
        try:
            # Never send shopper phone numbers to IOX, even if typed into the message.
            result = self._iox.match_intent(redact_text(text), hints)
        except IoxAuthError as exc:
            self.last_result = {"sent_to_iox": True, "error": "auth", "http_status": exc.status}
            logger.error("IOX match failed: %s", exc)
            return MSG_IOX_AUTH
        except IoxBadRequestError as exc:
            self.last_result = {"sent_to_iox": True, "error": "bad_request", "http_status": 400}
            logger.error("IOX match failed: %s", exc)
            return MSG_SHORT_PHRASE
        except IoxError as exc:
            self.last_result = {"sent_to_iox": True, "error": "test_failure", "http_status": exc.status}
            logger.error("IOX match failed: %s", exc)
            return MSG_IOX_DOWN
        self.last_result = {"sent_to_iox": True, "outcome": result.status,
                            "offer_id": result.offer.offer_id if result.offer else None}
        logger.info("IOX match status=%s offer_id=%s", result.status, self.last_result["offer_id"])

        if result.status == "clarify":
            return result.question or "Could you tell me a bit more about what you're looking for?"
        if result.status == "no_match" or result.offer is None:
            msg = "I couldn't find a live offer for that right now."
            return f"{msg} {result.suggestion}" if result.suggestion else msg

        offer = result.offer
        if offer.state != "live":
            return _STATE_MESSAGES.get(offer.state, "That offer isn't available right now.")
        if self._phase == "discovery":
            # Discovery test: the returned title only. Price has no currency field and expiresAt is not a
            # claim cutoff, so neither is shown; never turn metadata into ticket/pickup/pass claims.
            return offer.item_title
        # Read back the IOX-confirmed version so the thread always shows what IOX holds.
        try:
            confirmed = self._iox.get_offer(offer.offer_id)
        except IoxError as exc:
            logger.error("IOX getOffer failed: %s", exc)
            return MSG_IOX_DOWN
        if confirmed.state != "live":
            return _STATE_MESSAGES.get(confirmed.state, "That offer isn't available right now.")

        self._store.sessions[tkey] = Session(
            offer_id=confirmed.offer_id, offer_version=confirmed.version, shown_at=self._clock()
        )
        return render_offer(confirmed)

    def _claim(self, tkey: str) -> str:
        session = self._store.sessions.get(tkey)
        if session is None:
            return MSG_NOTHING_TO_CLAIM
        if session.claim_id is None and self._clock() - session.shown_at > self._ttl:
            del self._store.sessions[tkey]
            return MSG_SESSION_EXPIRED

        idem = self._hash("claim", f"{tkey}|{session.offer_id}|{session.offer_version}")
        try:
            result = self._iox.claim_offer(session.offer_id, session.offer_version, idem)
        except IoxError as exc:
            logger.error("IOX claim failed: %s", exc)
            return MSG_IOX_DOWN
        logger.info("IOX claim status=%s", result.status)

        if result.status in ("claimed", "already_claimed"):
            session.claim_id = result.claim_id
            session.claim_status = result.status
            return render_claim(result)

        # State reply without a claim: forget the offer so a later CLAIM can't target it.
        self._store.sessions.pop(tkey, None)
        return render_state(result)

    def _hash(self, kind: str, value: str) -> str:
        return hmac.new(self._salt, f"{kind}:{value}".encode("utf-8"), hashlib.sha256).hexdigest()


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[.!?]+$", "", (text or "").strip())).lower()


# ---- rendering (IOX fields only) ----------------------------------------------------------
def render_offer(offer: Offer, *, claimable: bool = True) -> str:
    """Only fields IOX actually returned; a missing field is left out, never filled in."""
    lines = [f"{offer.merchant_name}: {offer.item_title}" if offer.merchant_name else offer.item_title]
    if offer.price_display:
        lines.append(f"Price: {offer.price_display}")
    if offer.claim_cutoff:
        lines.append(f"Offer ends: {offer.claim_cutoff}")
    if offer.pickup_location:
        lines.append(f"Pickup: {offer.pickup_location}" + (f", {offer.pickup_window}" if offer.pickup_window else ""))
    if offer.details_url:
        lines.append(f"Details: {offer.details_url}")
    if claimable:
        lines.append("Reply CLAIM to claim it.")
    return "\n".join(lines)


def render_claim(result: ClaimResult) -> str:
    lines = ["You're all set. Your claim is confirmed." if result.status == "claimed" else "You've already claimed this one."]
    if result.pickup_location:
        lines.append(f"Pickup: {result.pickup_location}")
    if result.pickup_deadline:
        lines.append(f"Pick up by: {result.pickup_deadline}")
    if result.pass_install_url:
        lines.append(f"Add to Apple Wallet: {result.pass_install_url}")
    else:
        lines.append("Your Apple Wallet pass isn't ready yet. Reply PASS in a minute to get the link.")
    return "\n".join(lines)


def render_state(result: ClaimResult) -> str:
    return _STATE_MESSAGES.get(result.status, "That offer isn't available right now, so no claim was made.")
