"""IOX client: matchIntent, claimOffer, getOffer.

IMPORTANT: the routes and payload shapes here are the PROPOSED operations from the build
brief, not verified IOX endpoints. Map them to the real IOX interface (IOX_*_PATH env vars)
before the live demo. IOX is the source of truth for offers, inventory and claims: this
module never invents or caches stock.

`MockIoxClient` is a REHEARSAL stand-in (keyword matching, in-memory claims). Anything
produced through it must be labeled as a rehearsal, never presented as live IOX.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol
from zoneinfo import ZoneInfo

import httpx

logger = logging.getLogger(__name__)

MATCH_STATUSES = frozenset({"match", "clarify", "no_match"})
CLAIM_OK_STATUSES = frozenset({"claimed", "already_claimed"})
CLAIM_STATE_STATUSES = frozenset({"expired", "sold_out", "closed", "stale"})


class IoxError(RuntimeError):
    """IOX unreachable or returned something unusable. Message is safe to log (no secrets)."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class IoxBadRequestError(IoxError):
    """HTTP 400: intent blank or over 250 characters. Never treat this as no-match."""


class IoxAuthError(IoxError):
    """HTTP 401/403: the reader credential was missing or not accepted. Never treat this as no-match."""


@dataclass(frozen=True)
class Offer:
    offer_id: str
    version: str
    item_title: str
    price_display: str | None = None
    merchant_name: str | None = None
    claim_cutoff: str | None = None
    pickup_location: str | None = None
    pickup_window: str | None = None
    details_url: str | None = None
    state: str = "live"

    # Only what every IOX response carries. Optional fields are shown only when IOX sends them.
    REQUIRED = ("offer_id", "version", "item_title")

    @classmethod
    def from_payload(cls, data: Any) -> Offer:
        if not isinstance(data, dict):
            raise IoxError("IOX offer payload is not an object")
        missing = [k for k in cls.REQUIRED if not str(data.get(k) or "").strip()]
        if missing:
            # Never fill gaps with guesses: an incomplete offer is not rendered.
            raise IoxError(f"IOX offer missing required fields: {missing}")
        return cls(
            offer_id=str(data["offer_id"]),
            version=str(data["version"]),
            item_title=str(data["item_title"]),
            price_display=_opt(data.get("price_display")),
            merchant_name=_opt(data.get("merchant_name")),
            claim_cutoff=_opt(data.get("claim_cutoff")),
            pickup_location=_opt(data.get("pickup_location")),
            pickup_window=_opt(data.get("pickup_window")),
            details_url=_opt(data.get("details_url")),
            state=str(data.get("state") or "live").lower(),
        )


@dataclass(frozen=True)
class MatchResult:
    status: str  # match | clarify | no_match
    offer: Offer | None = None
    question: str | None = None
    suggestion: str | None = None


@dataclass(frozen=True)
class ClaimResult:
    status: str  # claimed | already_claimed | expired | sold_out | closed | stale
    claim_id: str | None = None
    pickup_location: str | None = None
    pickup_deadline: str | None = None
    pass_install_url: str | None = None
    offer: Offer | None = None


class IoxApi(Protocol):
    is_rehearsal: bool

    def match_intent(self, query: str, hints: dict[str, Any]) -> MatchResult: ...

    def claim_offer(self, offer_id: str, offer_version: str, idempotency_key: str) -> ClaimResult: ...

    def get_offer(self, offer_id: str) -> Offer: ...


def _opt(value: Any) -> str | None:
    text = str(value).strip() if value is not None else ""
    return text or None


def parse_match(data: Any) -> MatchResult:
    if not isinstance(data, dict):
        raise IoxError("IOX match response is not an object")
    status = str(data.get("status") or "").lower()
    if status not in MATCH_STATUSES:
        raise IoxError(f"IOX match returned unknown status {status!r}")
    offer = Offer.from_payload(data.get("offer")) if status == "match" else None
    return MatchResult(status=status, offer=offer, question=_opt(data.get("question")), suggestion=_opt(data.get("suggestion")))


def parse_claim(data: Any) -> ClaimResult:
    if not isinstance(data, dict):
        raise IoxError("IOX claim response is not an object")
    status = str(data.get("status") or "").lower()
    if status not in CLAIM_OK_STATUSES | CLAIM_STATE_STATUSES:
        raise IoxError(f"IOX claim returned unknown status {status!r}")
    if status in CLAIM_OK_STATUSES and not _opt(data.get("claim_id")):
        raise IoxError("IOX claim response missing claim_id")
    offer_raw = data.get("offer")
    return ClaimResult(
        status=status,
        claim_id=_opt(data.get("claim_id")),
        pickup_location=_opt(data.get("pickup_location")),
        pickup_deadline=_opt(data.get("pickup_deadline")),
        pass_install_url=_opt(data.get("pass_install_url")),
        offer=Offer.from_payload(offer_raw) if isinstance(offer_raw, dict) else None,
    )


class HttpIoxClient:
    """Calls IOX over HTTP. Routes are configurable because the real ones are not confirmed yet."""

    is_rehearsal = False

    def __init__(
        self,
        base_url: str,
        service_key: str,
        *,
        match_path: str = "/match-intent",
        claim_path: str = "/claims",
        offer_path: str = "/offers/{offer_id}",
        timeout: float = 8.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if not base_url or not service_key:
            raise IoxError("IOX_BASE_URL and IOX_SERVICE_KEY are required for live IOX mode")
        self._match_path = match_path
        self._claim_path = claim_path
        self._offer_path = offer_path
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {service_key}", "Accept": "application/json"},
            timeout=timeout,
            transport=transport,
        )

    def close(self) -> None:
        self._http.close()

    def _call(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            resp = self._http.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise IoxError(f"IOX request failed: {type(exc).__name__} on {method} {path}") from None
        if resp.status_code >= 500 or resp.status_code in (401, 403):
            raise IoxError(f"IOX {method} {path} -> HTTP {resp.status_code}")
        try:
            return resp.json()
        except ValueError:
            raise IoxError(f"IOX {method} {path} -> non-JSON body (HTTP {resp.status_code})") from None

    def match_intent(self, query: str, hints: dict[str, Any]) -> MatchResult:
        return parse_match(self._call("POST", self._match_path, json={"query": query, "hints": hints, "channel": "imessage"}))

    def claim_offer(self, offer_id: str, offer_version: str, idempotency_key: str) -> ClaimResult:
        return parse_claim(
            self._call(
                "POST",
                self._claim_path,
                json={"offer_id": offer_id, "offer_version": offer_version, "channel": "imessage"},
                headers={"Idempotency-Key": idempotency_key},
            )
        )

    def get_offer(self, offer_id: str) -> Offer:
        return Offer.from_payload(self._call("GET", self._offer_path.format(offer_id=offer_id)))


@dataclass
class MockIoxClient:
    """REHEARSAL ONLY: rules-based keyword matcher with one offer and idempotent in-memory claims."""

    offer: dict[str, Any] = field(
        default_factory=lambda: {
            "offer_id": "rehearsal-offer-1",
            "version": "v1",
            "merchant_name": "Rehearsal Print Studio",
            "item_title": "Limited risograph print",
            "price_display": "Free",
            "claim_cutoff": "today 5:00 PM",
            "pickup_location": "Booth 12 (rehearsal)",
            "pickup_window": "today 3:00-6:00 PM",
            "details_url": None,
            "state": "live",
        }
    )
    keywords: tuple[str, ...] = ("print", "poster", "art", "zine", "riso")
    vague_keywords: tuple[str, ...] = ("something", "anything", "stuff", "gift")
    inventory: int = 5
    pass_install_url: str | None = "https://example.invalid/rehearsal-pass"
    claims: dict[str, dict[str, Any]] = field(default_factory=dict)
    claim_calls: int = 0

    is_rehearsal = True

    def match_intent(self, query: str, hints: dict[str, Any]) -> MatchResult:
        words = query.lower()
        if any(k in words for k in self.keywords) or str(hints.get("category") or "").lower() in self.keywords:
            return parse_match({"status": "match", "offer": self.offer})
        if any(k in words for k in self.vague_keywords) and len(words.split()) <= 6:
            return parse_match({"status": "clarify", "question": "What kind of thing are you after: a print, a zine, something to wear?"})
        return parse_match({"status": "no_match", "suggestion": "Try asking for a print you can pick up today."})

    def claim_offer(self, offer_id: str, offer_version: str, idempotency_key: str) -> ClaimResult:
        self.claim_calls += 1
        if idempotency_key in self.claims:
            return parse_claim({**self.claims[idempotency_key], "status": "already_claimed"})
        state = str(self.offer.get("state", "live"))
        if offer_id != self.offer["offer_id"] or offer_version != self.offer["version"]:
            return parse_claim({"status": "stale", "offer": self.offer})
        if state != "live":
            return parse_claim({"status": state, "offer": self.offer})
        if self.inventory <= 0:
            return parse_claim({"status": "sold_out", "offer": self.offer})
        self.inventory -= 1
        record = {
            "status": "claimed",
            "claim_id": f"rehearsal-claim-{len(self.claims) + 1}",
            "pickup_location": self.offer["pickup_location"],
            "pickup_deadline": self.offer.get("pickup_window") or self.offer["claim_cutoff"],
            "pass_install_url": self.pass_install_url,
        }
        self.claims[idempotency_key] = record
        return parse_claim(record)

    def get_offer(self, offer_id: str) -> Offer:
        return Offer.from_payload(self.offer)


# ---- IOX demo discovery contract (from IOX, 2026-12-11; locally tested by IOX, not hosted yet) ----
#   GET {base}/demo/discover?intent=<text>   Authorization: Bearer <read-only-agent-token>
#   -> {"mode":"demo","outcome":"match"|"no_match","offers":[{offerId, productSku, title, offerPrice,
#       basePrice, expiresAt (ISO UTC), delivery{wallet,checkout}, keyId, issuer, signature}]}

def _fmt_money(value: Any) -> str | None:
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return None
    return "Free" if amount == 0 else f"${amount:,.2f}"  # IOX prices are USD only (confirmed 2026-12-11)


def _fmt_expiry(value: Any, tz: ZoneInfo) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return value.strip()  # show what IOX sent rather than guess
    local = dt.astimezone(tz)
    return f"{local:%b} {local.day}, {local:%Y} {local.hour % 12 or 12}:{local:%M} {local:%p} {local.tzname()}"


def parse_demo_discover(data: Any, tz: ZoneInfo) -> MatchResult:
    if not isinstance(data, dict):
        raise IoxError("IOX discover response is not an object")
    outcome = str(data.get("outcome") or "").lower()
    offers = data.get("offers") if isinstance(data.get("offers"), list) else []
    # Branch only on match / no_match (no clarify outcome exists in the tested contract).
    if outcome == "no_match":
        return MatchResult(status="no_match")
    if outcome != "match":
        raise IoxError(f"IOX discover returned unknown outcome {outcome!r}")
    if not offers:
        raise IoxError("IOX discover returned match with no offers")

    raw = offers[0]  # milestone 1: one live offer
    if not isinstance(raw, dict):
        raise IoxError("IOX offer is not an object")
    price = _fmt_money(raw.get("offerPrice"))
    base = _fmt_money(raw.get("basePrice"))
    if price and base and base not in (price, "Free") and float(raw["basePrice"]) > float(raw["offerPrice"]):
        price = f"{price} (was {base})"
    payload = {
        "offer_id": raw.get("offerId"),
        # The signature changes whenever signed terms change, so it identifies the version shown.
        "version": raw.get("signature") or raw.get("keyId") or raw.get("offerId"),
        "item_title": raw.get("title"),
        "price_display": price,
        "claim_cutoff": _fmt_expiry(raw.get("expiresAt"), tz),
        "state": "live",
    }
    return MatchResult(status="match", offer=Offer.from_payload(payload))


class DemoDiscoverIoxClient:
    """IOX milestone-1 client: discovery via GET /demo/discover only. No claim or offer lookup."""

    is_rehearsal = False

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        discover_path: str = "/demo/discover",
        event_tz: str = "UTC",
        timeout: float = 8.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if not base_url or not token:
            raise IoxError("IOX_BASE_URL and IOX_SERVICE_KEY are required for live IOX mode")
        self._path = discover_path
        self._tz = ZoneInfo(event_tz)
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            timeout=timeout,
            transport=transport,
        )

    def close(self) -> None:
        self._http.close()

    def match_intent(self, query: str, hints: dict[str, Any]) -> MatchResult:
        try:
            resp = self._http.get(self._path, params={"intent": query})
        except httpx.HTTPError as exc:
            raise IoxError(f"IOX request failed: {type(exc).__name__} on GET {self._path}") from None
        if resp.status_code in (401, 403):
            raise IoxAuthError(f"IOX GET {self._path} -> HTTP {resp.status_code} (reader credential missing or not accepted)", resp.status_code)
        if resp.status_code == 400:
            raise IoxBadRequestError(f"IOX GET {self._path} -> HTTP 400 (intent blank or over 250 characters)", 400)
        if resp.status_code != 200:
            raise IoxError(f"IOX GET {self._path} -> HTTP {resp.status_code}", resp.status_code)
        try:
            body = resp.json()
        except ValueError:
            raise IoxError(f"IOX GET {self._path} -> non-JSON body") from None
        return parse_demo_discover(body, self._tz)

    def claim_offer(self, offer_id: str, offer_version: str, idempotency_key: str) -> ClaimResult:
        raise IoxError("Claim is not part of the IOX demo discovery connection")

    def get_offer(self, offer_id: str) -> Offer:
        raise IoxError("Offer lookup by ID is not part of the IOX demo discovery connection")
