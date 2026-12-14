"""Moisha short-term rental competitor-monitoring & pricing advisor engine.

Ported from `janagrit/Moisha` TypeScript domain services:
- US-only property & ZIP validation (`usLocationService.ts`)
- Strict comparable matching (`competitorMatcher.ts`): never mixes studios/private rooms/shared rooms
  into entire-home benchmarks; separates exact-bedroom `primary` comps from ±1 bedroom `secondary` comps
- Immutable price-change tracking (`monitoringService.ts`): `previousPrice -> newPrice`, `$` & `%` delta
- Public Airbnb listing & neighborhood map extraction (`airbnbExtractor.ts`) + pasted card parser
"""

from __future__ import annotations

import base64
import html
import json
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, urlencode, urlparse

import httpx
from pydantic import BaseModel, Field

US_ONLY_ERROR_MESSAGE = (
    "Sorry, Moisha currently supports Airbnb properties located in the United States only. "
    "Please enter a valid US property address or ZIP code."
)

BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

PropertyType = Literal["entire_home", "private_room", "shared_room", "studio"]
MatchTier = Literal["primary", "secondary", "excluded"]
ActionState = Literal["needs_attention", "opportunity", "aligned", "incomplete"]

Amenity = Literal[
    "wifi",
    "kitchen",
    "free_parking",
    "washer_dryer",
    "workspace",
    "pool",
    "hot_tub",
    "patio",
    "pet_friendly",
    "ev_charger",
]

PROPERTY_TYPE_LABELS: dict[str, str] = {
    "entire_home": "Entire home",
    "private_room": "Private room",
    "shared_room": "Shared room",
    "studio": "Studio",
}

VALID_AMENITIES: frozenset[str] = frozenset(
    {
        "wifi",
        "kitchen",
        "free_parking",
        "washer_dryer",
        "workspace",
        "pool",
        "hot_tub",
        "patio",
        "pet_friendly",
        "ev_charger",
    }
)

US_STATE_CODES: frozenset[str] = frozenset(
    {
        "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA",
        "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD",
        "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ",
        "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC",
        "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY",
        "DC", "PR", "VI",
    }
)

US_STATE_NAMES: dict[str, str] = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA",
    "colorado": "CO", "connecticut": "CT", "delaware": "DE", "florida": "FL", "georgia": "GA",
    "hawaii": "HI", "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA",
    "kansas": "KS", "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD",
    "massachusetts": "MA", "michigan": "MI", "minnesota": "MN", "mississippi": "MS", "missouri": "MO",
    "montana": "MT", "nebraska": "NE", "nevada": "NV", "new hampshire": "NH", "new jersey": "NJ",
    "new mexico": "NM", "new york": "NY", "north carolina": "NC", "north dakota": "ND", "ohio": "OH",
    "oklahoma": "OK", "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC",
    "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT", "vermont": "VT",
    "virginia": "VA", "washington": "WA", "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY",
    "district of columbia": "DC", "puerto rico": "PR",
}

NON_US_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(canada|united kingdom|uk|england|scotland|france|germany|spain|italy|portugal|"
        r"australia|japan|mexico|brazil|colombia|argentina|peru|chile|costa rica|panama|india|"
        r"ireland|netherlands|switzerland|dubai|uae|singapore|thailand|indonesia|bali|greece|"
        r"croatia|turkey|south africa|new zealand|korea|taiwan|vietnam|philippines|ontario|"
        r"quebec|british columbia|alberta|toronto|vancouver|montreal|london|paris|berlin|rome|"
        r"madrid|barcelona|tokyo|sydney|melbourne|cancun|tulum|mexico city|bogota)\b",
        re.IGNORECASE,
    ),
    # Canadian postal code (e.g. M5V 2T6)
    re.compile(r"\b[A-CEGHJ-NPR-TVXY]\d[A-CEGHJ-NPR-TV-Z][ -]?\d[A-CEGHJ-NPR-TV-Z]\d\b", re.IGNORECASE),
    # UK postcode (e.g. SW1A 1AA, EC1A 1BB)
    re.compile(r"\b[A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2}\b", re.IGNORECASE),
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class PriceSnapshot(BaseModel):
    price: int
    recordedAt: str


class HostProperty(BaseModel):
    id: str
    airbnbUrl: str
    airbnbRoomId: str | None = None
    name: str
    address: str
    city: str
    state: str
    zipCode: str
    neighborhood: str
    latitude: float | None = None
    longitude: float | None = None
    propertyType: PropertyType = "entire_home"
    bedrooms: int = Field(ge=0, le=20)
    bathrooms: float | None = None
    guestCapacity: int | None = None
    nightlyPrice: int | None = None
    photoUrl: str | None = None
    amenities: list[str] = Field(default_factory=list)
    createdAt: str


class CompetitorListing(BaseModel):
    id: str
    airbnbUrl: str
    airbnbRoomId: str | None = None
    name: str
    propertyType: PropertyType = "entire_home"
    bedrooms: int = Field(ge=0, le=20)
    bathrooms: float | None = None
    guestCapacity: int | None = None
    nightlyPrice: int = Field(gt=0)
    previousPrice: int | None = None
    photoUrl: str | None = None
    locationNote: str | None = None
    amenities: list[str] = Field(default_factory=list)
    lastCheckedAt: str
    priceHistory: list[PriceSnapshot] = Field(default_factory=list)


class PriceChangeEvent(BaseModel):
    id: str
    competitorId: str
    competitorName: str
    competitorPhotoUrl: str | None = None
    airbnbUrl: str
    bedrooms: int
    propertyType: PropertyType
    previousPrice: int
    newPrice: int
    deltaAmount: int
    percentChange: float
    changedAt: str


class EmailAlertConfig(BaseModel):
    email: str = ""
    enabled: bool = False


class MonitoringState(BaseModel):
    isPrototype: bool = False
    property: HostProperty | None = None
    competitors: list[CompetitorListing] = Field(default_factory=list)
    priceChanges: list[PriceChangeEvent] = Field(default_factory=list)
    lastCheckedAt: str | None = None
    previousCheckAt: str | None = None
    lastCheckChangesCount: int = 0
    emailConfig: EmailAlertConfig = Field(default_factory=EmailAlertConfig)


class EvaluatedCompetitor(BaseModel):
    listing: CompetitorListing
    tier: MatchTier
    matchScore: int
    matchReason: str
    priceDiffFromMine: int | None = None
    percentDiffFromMine: float | None = None


class MarketOverviewStats(BaseModel):
    comparableCount: int
    competitorAveragePrice: int | None = None
    myPriceVsAverageDollar: int | None = None
    myPriceVsAveragePercent: float | None = None
    cheapestComparable: CompetitorListing | None = None
    mostExpensiveComparable: CompetitorListing | None = None
    changesSinceLastCheck: int = 0
    actionState: ActionState
    actionSummary: str


# ---------------------------------------------------------------------------
# URL & US Location Helpers
# ---------------------------------------------------------------------------


def parse_airbnb_listing_url(raw_url: str) -> tuple[str, str | None] | None:
    """Validate an Airbnb URL and return `(normalized_url, room_id)` or `None`."""
    trimmed = raw_url.strip()
    if not trimmed:
        return None
    with_proto = trimmed if re.match(r"^https?://", trimmed, re.IGNORECASE) else f"https://{trimmed}"
    try:
        parsed = urlparse(with_proto)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    host = parsed.hostname.lower()
    if not re.match(r"^([a-z0-9-]+\.)?airbnb\.[a-z.]{2,6}$", host):
        return None
    m = re.search(r"/rooms/(\d{4,25})", parsed.path)
    room_id = m.group(1) if m else None
    clean_url = (
        f"https://www.airbnb.com/rooms/{room_id}"
        if room_id
        else f"{parsed.scheme}://{host}{parsed.path}"
    )
    return clean_url, room_id


def check_offline_us_address_heuristic(raw_input: str) -> dict[str, Any]:
    cleaned = re.sub(r"\s+", " ", raw_input.strip())
    if not cleaned:
        return {"valid": False, "city": "", "state": "", "zipCode": ""}

    for pattern in NON_US_PATTERNS:
        if pattern.search(cleaned):
            return {"valid": False, "city": "", "state": "", "zipCode": ""}

    if re.match(r"^\d{5}(-\d{4})?$", cleaned):
        zip5 = cleaned[:5]
        numeric = int(zip5)
        if 501 <= numeric <= 99950:
            return {"valid": True, "city": f"ZIP {zip5}", "state": "US", "zipCode": zip5}
        return {"valid": False, "city": "", "state": "", "zipCode": ""}

    zip_match = re.search(r"\b(\d{5})(?:-\d{4})?\b", cleaned)
    zip_code = zip_match.group(1) if zip_match else ""

    detected_state = ""
    comma_segments = [s.strip() for s in cleaned.split(",") if s.strip()]
    raw_tokens = [t for t in re.split(r"[\s,]+", cleaned) if t]

    # Prefer explicit 2-letter state abbreviation near the end (avoids matching "Florida Ave" as FL)
    if len(raw_tokens) >= 2:
        for tok in reversed(raw_tokens):
            if re.match(r"^[A-Z]{2}$", tok) and tok in US_STATE_CODES:
                detected_state = tok
                break

    if not detected_state and len(comma_segments) >= 2:
        tail = comma_segments[-1]
        tail_m = re.match(r"^([a-zA-Z]{2})(?:\s+\d{5}(?:-\d{4})?)?$", tail)
        if tail_m and tail_m.group(1).upper() in US_STATE_CODES:
            detected_state = tail_m.group(1).upper()

    if not detected_state:
        lower = cleaned.lower()
        for state_name, abbr in US_STATE_NAMES.items():
            if re.search(rf"\b{re.escape(state_name)}\b", lower):
                detected_state = abbr
                break

    if not zip_code and not detected_state:
        return {"valid": False, "city": "", "state": "", "zipCode": ""}

    parts = [p.strip() for p in cleaned.split(",") if p.strip()]
    city = (
        re.sub(r"\b\d{5}(-\d{4})?\b", "", parts[1]).strip()
        if len(parts) >= 2
        else parts[0]
    )
    return {
        "valid": True,
        "city": city or (f"ZIP {zip_code}" if zip_code else "United States"),
        "state": detected_state or "US",
        "zipCode": zip_code,
    }


def validate_and_resolve_us_location(
    raw_location: str,
    *,
    http_client: httpx.Client | None = None,
    allow_network: bool = True,
) -> dict[str, Any]:
    """Validate that `raw_location` is in the United States and resolve city/state/ZIP."""
    cleaned = raw_location.strip()
    if not cleaned:
        return {"ok": False, "error": "Please enter a US property address or ZIP code."}

    for pattern in NON_US_PATTERNS:
        if pattern.search(cleaned):
            return {"ok": False, "error": US_ONLY_ERROR_MESSAGE}

    if allow_network:
        is_zip_only = bool(re.match(r"^\d{5}(-\d{4})?$", cleaned))
        query = f"{cleaned[:5]}, United States" if is_zip_only else cleaned
        url = (
            "https://nominatim.openstreetmap.org/search?"
            + urlencode({"format": "jsonv2", "addressdetails": "1", "limit": "3", "q": query})
        )
        own_client = http_client is None
        client = http_client or httpx.Client(timeout=4.5)
        try:
            resp = client.get(
                url,
                headers={"User-Agent": "MoishaCompetitorMonitor/1.0", "Accept": "application/json"},
            )
            if resp.status_code == 200:
                results = resp.json()
                if isinstance(results, list) and results:
                    us_hit = next(
                        (
                            r
                            for r in results
                            if isinstance(r, dict)
                            and ((r.get("address") or {}).get("country_code") or "").lower() == "us"
                        ),
                        None,
                    )
                    if not us_hit:
                        return {"ok": False, "error": US_ONLY_ERROR_MESSAGE}
                    addr = us_hit.get("address") or {}
                    iso_lvl = addr.get("ISO3166-2-lvl4") or ""
                    iso_state = iso_lvl[3:] if iso_lvl.startswith("US-") else ""
                    state_lower = (addr.get("state") or "").lower()
                    state = iso_state or US_STATE_NAMES.get(state_lower) or addr.get("state") or "US"
                    county_clean = re.sub(r"\s+County$", "", addr.get("county") or "", flags=re.IGNORECASE)
                    city = addr.get("city") or addr.get("town") or addr.get("village") or county_clean or ""
                    postcode = addr.get("postcode") or ""
                    zip_code = postcode[:5] if postcode else (cleaned[:5] if is_zip_only else "")
                    subarea = addr.get("neighbourhood") or addr.get("suburb") or ""
                    street = (
                        f"{addr['house_number']} {addr['road']}"
                        if addr.get("house_number") and addr.get("road")
                        else addr.get("road") or ("" if is_zip_only else cleaned.split(",")[0].strip())
                    )
                    formatted = ", ".join(p for p in (street, city, state, zip_code) if p) or cleaned
                    neighborhood = ", ".join(p for p in (subarea or city, state) if p) or cleaned
                    lat = float(us_hit["lat"]) if us_hit.get("lat") is not None else None
                    lon = float(us_hit["lon"]) if us_hit.get("lon") is not None else None
                    return {
                        "ok": True,
                        "formattedAddress": formatted,
                        "city": city or (f"ZIP {zip_code}" if zip_code else "United States"),
                        "state": state,
                        "zipCode": zip_code,
                        "neighborhood": neighborhood,
                        "latitude": lat,
                        "longitude": lon,
                    }
        except Exception:
            pass
        finally:
            if own_client:
                client.close()

    offline = check_offline_us_address_heuristic(cleaned)
    if not offline["valid"]:
        return {"ok": False, "error": US_ONLY_ERROR_MESSAGE}
    neighborhood = ", ".join(p for p in (offline["city"], offline["state"]) if p)
    return {
        "ok": True,
        "formattedAddress": cleaned,
        "city": offline["city"],
        "state": offline["state"],
        "zipCode": offline["zipCode"],
        "neighborhood": neighborhood,
        "latitude": None,
        "longitude": None,
    }


def build_comparable_airbnb_search_url(prop: HostProperty) -> str:
    room_type = (
        "Private room"
        if prop.propertyType == "private_room"
        else "Shared room"
        if prop.propertyType == "shared_room"
        else "Entire home/apt"
    )
    params: list[tuple[str, str]] = [("room_types[]", room_type)]
    if prop.propertyType != "studio" and prop.bedrooms > 0:
        params.append(("min_bedrooms", str(prop.bedrooms)))
        params.append(("max_bedrooms", str(prop.bedrooms)))
    if prop.latitude is not None and prop.longitude is not None:
        delta = 0.008
        params.extend(
            [
                ("ne_lat", f"{prop.latitude + delta:.5f}"),
                ("ne_lng", f"{prop.longitude + delta:.5f}"),
                ("sw_lat", f"{prop.latitude - delta:.5f}"),
                ("sw_lng", f"{prop.longitude - delta:.5f}"),
                ("search_by_map", "true"),
            ]
        )
    loc = ", ".join(p for p in (prop.city, prop.state, prop.zipCode) if p) or prop.address
    return f"https://www.airbnb.com/s/{quote(loc)}/homes?{urlencode(params)}"


# ---------------------------------------------------------------------------
# Strict Comparable Matching & Market Overview
# ---------------------------------------------------------------------------


def evaluate_competitor_match(
    my_property: HostProperty,
    competitor: CompetitorListing,
) -> EvaluatedCompetitor:
    price_diff = (
        competitor.nightlyPrice - my_property.nightlyPrice
        if my_property.nightlyPrice is not None
        else None
    )
    pct_diff = (
        round(((competitor.nightlyPrice - my_property.nightlyPrice) / my_property.nightlyPrice) * 100, 1)
        if my_property.nightlyPrice is not None and my_property.nightlyPrice > 0
        else None
    )

    if my_property.propertyType == "entire_home" and competitor.propertyType != "entire_home":
        return EvaluatedCompetitor(
            listing=competitor,
            tier="excluded",
            matchScore=0,
            matchReason=f"Excluded: {PROPERTY_TYPE_LABELS[competitor.propertyType]} (your listing is an entire home)",
            priceDiffFromMine=price_diff,
            percentDiffFromMine=pct_diff,
        )

    if my_property.propertyType != "entire_home" and competitor.propertyType != my_property.propertyType:
        return EvaluatedCompetitor(
            listing=competitor,
            tier="excluded",
            matchScore=0,
            matchReason=(
                f"Excluded: {PROPERTY_TYPE_LABELS[competitor.propertyType]} "
                f"does not match {PROPERTY_TYPE_LABELS[my_property.propertyType]}"
            ),
            priceDiffFromMine=price_diff,
            percentDiffFromMine=pct_diff,
        )

    if my_property.bedrooms > 0 and competitor.bedrooms == 0:
        return EvaluatedCompetitor(
            listing=competitor,
            tier="excluded",
            matchScore=0,
            matchReason="Excluded: Studio / 0 bedrooms",
            priceDiffFromMine=price_diff,
            percentDiffFromMine=pct_diff,
        )

    bedroom_gap = abs(competitor.bedrooms - my_property.bedrooms)
    if bedroom_gap >= 2:
        return EvaluatedCompetitor(
            listing=competitor,
            tier="excluded",
            matchScore=0,
            matchReason=f"Excluded: {competitor.bedrooms} bedrooms vs. your {my_property.bedrooms} bedrooms",
            priceDiffFromMine=price_diff,
            percentDiffFromMine=pct_diff,
        )

    score = 75 if bedroom_gap == 0 else 45
    notes = [
        f"{competitor.bedrooms}-bed {PROPERTY_TYPE_LABELS[competitor.propertyType].lower()}"
        if bedroom_gap == 0
        else f"{competitor.bedrooms}-bed (±1 bedroom)"
    ]

    if my_property.bathrooms is not None and competitor.bathrooms is not None:
        bath_diff = abs(competitor.bathrooms - my_property.bathrooms)
        if bath_diff <= 0.5:
            score += 10
        elif bath_diff <= 1.0:
            score += 5

    if my_property.guestCapacity is not None and competitor.guestCapacity is not None:
        if abs(competitor.guestCapacity - my_property.guestCapacity) <= 2:
            score += 8
            notes.append("similar capacity")

    if my_property.amenities and competitor.amenities:
        my_set = set(my_property.amenities)
        shared_count = sum(1 for a in competitor.amenities if a in my_set)
        if shared_count > 0:
            score += min(12, shared_count * 4)
            notes.append(f"{shared_count} shared {'amenity' if shared_count == 1 else 'amenities'}")

    return EvaluatedCompetitor(
        listing=competitor,
        tier="primary" if bedroom_gap == 0 else "secondary",
        matchScore=min(100, score),
        matchReason=" · ".join(notes),
        priceDiffFromMine=price_diff,
        percentDiffFromMine=pct_diff,
    )


def partition_competitors(
    my_property: HostProperty,
    competitors: list[CompetitorListing],
) -> dict[str, list[EvaluatedCompetitor]]:
    primary: list[EvaluatedCompetitor] = []
    secondary: list[EvaluatedCompetitor] = []
    excluded: list[EvaluatedCompetitor] = []
    for comp in competitors:
        ev = evaluate_competitor_match(my_property, comp)
        if ev.tier == "primary":
            primary.append(ev)
        elif ev.tier == "secondary":
            secondary.append(ev)
        else:
            excluded.append(ev)
    primary.sort(key=lambda x: x.matchScore, reverse=True)
    secondary.sort(key=lambda x: x.matchScore, reverse=True)
    return {"primary": primary, "secondary": secondary, "excluded": excluded}


def compute_market_overview(
    my_property: HostProperty,
    primary_matches: list[EvaluatedCompetitor],
    price_changes: list[PriceChangeEvent],
    previous_check_at: str | None,
    last_check_changes_count: int,
) -> MarketOverviewStats:
    comparable_count = len(primary_matches)
    primary_ids = {m.listing.id for m in primary_matches}
    recent_primary_changes = (
        sum(1 for ev in price_changes if ev.competitorId in primary_ids and ev.changedAt > previous_check_at)
        if previous_check_at
        else last_check_changes_count
    )

    if comparable_count == 0:
        return MarketOverviewStats(
            comparableCount=0,
            changesSinceLastCheck=recent_primary_changes,
            actionState="incomplete",
            actionSummary=f"Add {my_property.bedrooms}-bedroom entire-home competitors nearby to benchmark your price.",
        )

    listings = [m.listing for m in primary_matches]
    avg_price = round(sum(item.nightlyPrice for item in listings) / len(listings))
    cheapest = min(listings, key=lambda x: x.nightlyPrice)
    most_expensive = max(listings, key=lambda x: x.nightlyPrice)

    if my_property.nightlyPrice is None:
        return MarketOverviewStats(
            comparableCount=comparable_count,
            competitorAveragePrice=avg_price,
            cheapestComparable=cheapest,
            mostExpensiveComparable=most_expensive,
            changesSinceLastCheck=recent_primary_changes,
            actionState="incomplete",
            actionSummary=f"Competitor average is ${avg_price}/night. Add your current nightly price to compare.",
        )

    diff_dollar = my_property.nightlyPrice - avg_price
    diff_pct = round((diff_dollar / avg_price) * 100, 1) if avg_price > 0 else 0.0

    action_state: ActionState = "aligned"
    action_summary = (
        f"Your ${my_property.nightlyPrice}/night rate is in line with the "
        f"${avg_price}/night neighborhood average."
    )
    if diff_pct > 12:
        action_state = "needs_attention"
        action_summary = (
            f"Your property is priced ${diff_dollar}/night (+{diff_pct}%) above comparable "
            f"{my_property.bedrooms}-bedroom listings (${avg_price} avg). Review recent competitor drops."
        )
    elif diff_pct < -12:
        action_state = "opportunity"
        action_summary = (
            f"Your property is priced ${abs(diff_dollar)}/night ({abs(diff_pct)}%) below comparable "
            f"{my_property.bedrooms}-bedroom listings (${avg_price} avg). You may have room to raise your rate."
        )

    return MarketOverviewStats(
        comparableCount=comparable_count,
        competitorAveragePrice=avg_price,
        myPriceVsAverageDollar=diff_dollar,
        myPriceVsAveragePercent=diff_pct,
        cheapestComparable=cheapest,
        mostExpensiveComparable=most_expensive,
        changesSinceLastCheck=recent_primary_changes,
        actionState=action_state,
        actionSummary=action_summary,
    )


# ---------------------------------------------------------------------------
# Price Check Diffing & Pasted Airbnb Search Text Parser
# ---------------------------------------------------------------------------


def record_price_check(
    state: MonitoringState,
    observed_prices_by_id: dict[str, int | float],
    checked_at_iso: str | None = None,
) -> tuple[MonitoringState, list[PriceChangeEvent]]:
    checked_at = checked_at_iso or _now_iso()
    detected_changes: list[PriceChangeEvent] = []
    updated_competitors: list[CompetitorListing] = []

    for comp in state.competitors:
        raw_obs = observed_prices_by_id.get(comp.id)
        next_price = (
            round(float(raw_obs))
            if isinstance(raw_obs, (int, float)) and raw_obs > 0
            else comp.nightlyPrice
        )
        if next_price != comp.nightlyPrice:
            delta_amt = next_price - comp.nightlyPrice
            pct_chg = round((delta_amt / comp.nightlyPrice) * 100, 1)
            detected_changes.append(
                PriceChangeEvent(
                    id=f"chg-{int(time.time() * 1000)}-{uuid.uuid4().hex[:5]}",
                    competitorId=comp.id,
                    competitorName=comp.name,
                    competitorPhotoUrl=comp.photoUrl,
                    airbnbUrl=comp.airbnbUrl,
                    bedrooms=comp.bedrooms,
                    propertyType=comp.propertyType,
                    previousPrice=comp.nightlyPrice,
                    newPrice=next_price,
                    deltaAmount=delta_amt,
                    percentChange=pct_chg,
                    changedAt=checked_at,
                )
            )
            history = [*comp.priceHistory, PriceSnapshot(price=next_price, recordedAt=checked_at)][-60:]
            updated_competitors.append(
                comp.model_copy(
                    update={
                        "previousPrice": comp.nightlyPrice,
                        "nightlyPrice": next_price,
                        "lastCheckedAt": checked_at,
                        "priceHistory": history,
                    }
                )
            )
        else:
            updated_competitors.append(comp.model_copy(update={"lastCheckedAt": checked_at}))

    next_state = state.model_copy(
        update={
            "competitors": updated_competitors,
            "priceChanges": [*detected_changes, *state.priceChanges][:200],
            "previousCheckAt": state.lastCheckedAt,
            "lastCheckedAt": checked_at,
            "lastCheckChangesCount": len(detected_changes),
        }
    )
    return next_state, detected_changes


def parse_pasted_airbnb_search_text(raw_text: str) -> list[dict[str, Any]]:
    """Parse pasted Airbnb search card text into candidate competitor dicts."""
    lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    results: list[dict[str, Any]] = []
    price_re = re.compile(
        r"\$([\d,]+)\s*(?:for\s*(\d+)\s*nights?|/\s*night|per\s*night|night|total)?",
        re.IGNORECASE,
    )
    last_price_idx = -1

    for i, line in enumerate(lines):
        if not re.search(r"\$\d", line):
            continue
        m = price_re.search(line)
        if not m:
            continue
        raw_dollar = int(m.group(1).replace(",", ""))
        nights = max(1, int(m.group(2))) if m.group(2) else 1
        if raw_dollar < 25 or raw_dollar > 25000:
            continue
        nightly_price = round(raw_dollar / nights)

        win_start = max(last_price_idx + 1, i - 6)
        ctx = lines[win_start:i]
        last_price_idx = i

        bedrooms: int | None = None
        bathrooms: float | None = None
        prop_type: PropertyType = "entire_home"
        name = ""

        for cl in ctx:
            if re.search(r"\bprivate room\b|\broom in\b", cl, re.IGNORECASE):
                prop_type = "private_room"
            elif re.search(r"\bshared room\b", cl, re.IGNORECASE):
                prop_type = "shared_room"
            elif re.search(r"\bstudio\b", cl, re.IGNORECASE):
                prop_type = "studio"
                bedrooms = 0

            bed_m = re.search(r"(\d+)\s*bedrooms?", cl, re.IGNORECASE) or re.search(
                r"(\d+)\s*br\b", cl, re.IGNORECASE
            )
            if bed_m:
                bedrooms = int(bed_m.group(1))

            bath_m = re.search(
                r"(\d+(?:\.\d+)?)\s*(?:shared\s+|private\s+)?baths?\b",
                cl,
                re.IGNORECASE,
            )
            if bath_m:
                bathrooms = float(bath_m.group(1))

        for cl in ctx:
            if re.match(r"^(superhost|guest favorite|new|plus)$", cl, re.IGNORECASE):
                continue
            if re.match(r"^\d+\.\d+\s*\(\d+\)", cl) or "★" in cl:
                continue
            if re.search(r"\b(bedrooms?|beds?|baths?|studio)\b", cl, re.IGNORECASE) and "·" in cl:
                continue
            if re.match(r"^(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\s+\d", cl, re.IGNORECASE):
                continue
            if re.match(
                r"^(home|apartment|townhouse|condo|loft|guesthouse|villa|cabin|bungalow|place|room|unit|studio)\s+in\s+",
                cl,
                re.IGNORECASE,
            ):
                if not name:
                    name = cl
                continue
            name = cl
            break

        if bedrooms is None:
            bedrooms = 0 if prop_type == "studio" else 1
        if not name:
            name = (
                f"Nearby Studio (${nightly_price}/nt)"
                if prop_type == "studio"
                else f"{bedrooms}-Bedroom Listing (${nightly_price}/nt)"
            )

        if not any(
            r["name"] == name and r["nightlyPrice"] == nightly_price and r["bedrooms"] == bedrooms
            for r in results
        ):
            results.append(
                {
                    "name": name,
                    "propertyType": prop_type,
                    "bedrooms": bedrooms,
                    "bathrooms": bathrooms,
                    "nightlyPrice": nightly_price,
                }
            )
    return results


# ---------------------------------------------------------------------------
# Live Public Airbnb Listing & Map Extractor
# ---------------------------------------------------------------------------


def _extract_meta_content(raw_html: str, prop: str) -> str | None:
    p = re.escape(prop)
    m = re.search(
        rf'<meta[^>]+property=["\']{p}["\'][^>]+content=["\']([^"\']+)["\']',
        raw_html,
        re.IGNORECASE,
    ) or re.search(
        rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']{p}["\']',
        raw_html,
        re.IGNORECASE,
    )
    return html.unescape(m.group(1)).strip() if m else None


def _map_property_type(type_header: str, bedrooms: int) -> PropertyType:
    lower = type_header.lower()
    if re.search(r"\bshared\s+room\b", lower):
        return "shared_room"
    if re.search(r"\bprivate\s+room\b|\broom\s+in\b", lower):
        return "private_room"
    if re.search(r"\bstudio\b", lower) or bedrooms == 0:
        return "studio"
    return "entire_home"


def _map_amenity_titles(titles: list[str]) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for t in titles:
        low = t.lower()
        candidates: list[str] = []
        if "wifi" in low or "wi-fi" in low or "internet" in low:
            candidates.append("wifi")
        if "kitchen" in low:
            candidates.append("kitchen")
        if "free parking" in low or "free street parking" in low or "driveway parking" in low:
            candidates.append("free_parking")
        if "washer" in low or "dryer" in low or "laundry" in low:
            candidates.append("washer_dryer")
        if "workspace" in low or "desk" in low:
            candidates.append("workspace")
        if re.search(r"\bpool\b", low):
            candidates.append("pool")
        if "hot tub" in low or "jacuzzi" in low:
            candidates.append("hot_tub")
        if any(k in low for k in ("patio", "balcony", "backyard", "deck")):
            candidates.append("patio")
        if "pets allowed" in low or "pet friendly" in low:
            candidates.append("pet_friendly")
        if "ev charger" in low or "electric vehicle" in low:
            candidates.append("ev_charger")
        for c in candidates:
            if c not in seen:
                seen.add(c)
                found.append(c)
    return found


def _parse_room_counts(text: str) -> dict[str, Any]:
    is_studio = bool(re.search(r"\bstudio\b", text, re.IGNORECASE))
    bed_m = re.search(r"(\d+)\s*bedrooms?", text, re.IGNORECASE)
    bath_m = re.search(r"(\d+(?:\.\d+)?)\s*(?:shared\s+|private\s+)?baths?", text, re.IGNORECASE)
    guest_m = re.search(r"(\d+)\s*guests?", text, re.IGNORECASE)
    return {
        "isStudio": is_studio,
        "bedrooms": 0 if is_studio else (int(bed_m.group(1)) if bed_m else None),
        "bathrooms": float(bath_m.group(1)) if bath_m else None,
        "guests": int(guest_m.group(1)) if guest_m else None,
    }


def _is_likely_us_coordinates(lat: float, lng: float) -> bool:
    continental = 24.3 <= lat <= 49.5 and -125.0 <= lng <= -66.8
    alaska = 51.0 <= lat <= 71.5 and -170.0 <= lng <= -129.9
    hawaii = 18.8 <= lat <= 22.4 and -160.5 <= lng <= -154.7
    pr_vi = 17.6 <= lat <= 18.6 and -67.4 <= lng <= -64.5
    return continental or alaska or hawaii or pr_vi


def _parse_airbnb_search_html(raw_html: str) -> list[dict[str, Any]]:
    m = re.search(
        r'<script[^>]*id="data-deferred-state-0"[^>]*>([\s\S]*?)</script>',
        raw_html,
        re.IGNORECASE,
    )
    if not m:
        return []
    try:
        data = json.loads(m.group(1))
    except ValueError:
        return []

    results: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
            return
        if not isinstance(node, dict):
            return

        if node.get("__typename") == "StaySearchResult":
            demand = node.get("demandStayListing") or {}
            b64 = demand.get("id") if isinstance(demand, dict) else ""
            room_id: str | None = None
            if isinstance(b64, str) and b64:
                try:
                    decoded = base64.b64decode(b64 + "===").decode("utf-8", errors="ignore")
                    parts = decoded.split(":")
                    if len(parts) > 1 and parts[1].isdigit():
                        room_id = parts[1]
                except Exception:
                    room_id = None
            if not room_id or room_id in seen_ids:
                return

            sdp = node.get("structuredDisplayPrice") or {}
            pl = (sdp.get("primaryLine") if isinstance(sdp, dict) else None) or {}
            price_str = pl.get("discountedPrice") or pl.get("price") or pl.get("accessibilityLabel") or ""
            orig_str = pl.get("originalPrice") or ""
            qual_str = f"{pl.get('qualifier') or ''} {pl.get('accessibilityLabel') or ''}"
            nights_m = re.search(r"for\s+(\d+)\s+nights?", qual_str, re.IGNORECASE)
            nights = max(1, int(nights_m.group(1))) if nights_m else 1

            pm = re.search(r"\$([\d,]+)", str(price_str))
            om = re.search(r"\$([\d,]+)", str(orig_str))
            raw_price = int(pm.group(1).replace(",", "")) if pm else 0
            raw_orig = int(om.group(1).replace(",", "")) if om else 0
            if raw_price <= 0:
                return

            nightly_price = round(raw_price / nights)
            orig_nightly = (
                round(raw_orig / nights)
                if raw_orig > 0 and round(raw_orig / nights) != nightly_price
                else None
            )

            header_title = node.get("title") if isinstance(node.get("title"), str) else ""
            subtitle = node.get("subtitle") if isinstance(node.get("subtitle"), str) else ""
            name_loc = node.get("nameLocalized") or {}
            loc_name = (
                name_loc.get("localizedStringWithTranslationPreference")
                if isinstance(name_loc, dict)
                else ""
            ) or ""
            best_name = (subtitle or loc_name or header_title or f"Listing #{room_id}").strip()

            sc = node.get("structuredContent") or {}
            p_lines = (sc.get("primaryLine") if isinstance(sc, dict) else None) or []
            p_text = " · ".join(
                str(x.get("body")) for x in p_lines if isinstance(x, dict) and x.get("body")
            )
            combined = f"{header_title} · {best_name} · {p_text}"
            counts = _parse_room_counts(combined)
            inferred_beds = counts["bedrooms"]
            if inferred_beds is None:
                bm = re.search(r"\b(\d+)\s*(?:br|bd|bed)\b", best_name, re.IGNORECASE)
                inferred_beds = int(bm.group(1)) if bm else None

            prop_type = _map_property_type(f"{header_title} {p_text}", inferred_beds if inferred_beds is not None else 1)
            pics = node.get("contextualPictures") or []
            first_pic = pics[0].get("picture") if isinstance(pics, list) and pics and isinstance(pics[0], dict) else None
            photo_url = first_pic if isinstance(first_pic, str) and first_pic.startswith("https://") else None

            seen_ids.add(room_id)
            results.append(
                {
                    "roomId": room_id,
                    "name": best_name,
                    "headerTitle": header_title,
                    "propertyType": prop_type,
                    "bedrooms": 0 if prop_type == "studio" else inferred_beds,
                    "bathrooms": counts["bathrooms"],
                    "nightlyPrice": nightly_price,
                    "originalNightlyPrice": orig_nightly,
                    "photoUrl": photo_url,
                }
            )
            return

        for val in node.values():
            walk(val)

    walk(data)
    return results


def _fetch_bounding_box_cards(
    client: httpx.Client,
    *,
    lat: float,
    lng: float,
    delta: float,
    slug: str | None = None,
    property_type: PropertyType | None = None,
    bedrooms: int | None = None,
    check_in: str | None = None,
    check_out: str | None = None,
) -> list[dict[str, Any]]:
    params: list[tuple[str, str]] = [
        ("currency", "USD"),
        ("ne_lat", f"{lat + delta:.5f}"),
        ("ne_lng", f"{lng + delta:.5f}"),
        ("sw_lat", f"{lat - delta:.5f}"),
        ("sw_lng", f"{lng - delta:.5f}"),
        ("search_by_map", "true"),
    ]
    if property_type:
        rt = (
            "Private room"
            if property_type == "private_room"
            else "Shared room"
            if property_type == "shared_room"
            else "Entire home/apt"
        )
        params.append(("room_types[]", rt))
    if bedrooms is not None and bedrooms > 0:
        params.append(("min_bedrooms", str(bedrooms)))
        params.append(("max_bedrooms", str(bedrooms)))
    if check_in and check_out:
        params.append(("checkin", check_in))
        params.append(("checkout", check_out))

    path_part = f"/s/{quote(slug)}/homes" if slug else "/s/homes"
    url = f"https://www.airbnb.com{path_part}?{urlencode(params)}"
    try:
        resp = client.get(
            url,
            headers={
                "User-Agent": BROWSER_UA,
                "Accept-Language": "en-US,en;q=0.9",
                "Accept": "text/html,application/xhtml+xml",
            },
            follow_redirects=True,
        )
        if resp.status_code != 200:
            return []
        return _parse_airbnb_search_html(resp.text)
    except Exception:
        return []


def _fetch_public_airbnb_room_core(client: httpx.Client, room_id: str) -> dict[str, Any] | None:
    airbnb_url = f"https://www.airbnb.com/rooms/{room_id}"
    try:
        resp = client.get(
            f"{airbnb_url}?currency=USD",
            headers={
                "User-Agent": BROWSER_UA,
                "Accept-Language": "en-US,en;q=0.9",
                "Accept": "text/html,application/xhtml+xml",
            },
            follow_redirects=True,
        )
    except Exception:
        return None
    if resp.status_code != 200:
        return None
    raw_html = resp.text

    og_title = _extract_meta_content(raw_html, "og:title") or ""
    og_desc = _extract_meta_content(raw_html, "og:description") or ""
    og_image = _extract_meta_content(raw_html, "og:image")

    sharing_title = ""
    sharing_prop_type = ""
    person_capacity: int | None = None
    sharing_image: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    amenity_titles: list[str] = []

    for sm in re.finditer(
        r'<script[^>]*id="data-(?:deferred-state-0|injector-instances)"[^>]*>([\s\S]*?)</script>',
        raw_html,
        re.IGNORECASE,
    ):
        chunk = sm.group(1)
        if latitude is None:
            lat_m = re.search(r'"latitude"\s*:\s*(-?\d+\.\d+)', chunk)
            lng_m = re.search(r'"longitude"\s*:\s*(-?\d+\.\d+)', chunk)
            if lat_m and lng_m:
                latitude = float(lat_m.group(1))
                longitude = float(lng_m.group(1))

        for am in re.finditer(
            r'"__typename"\s*:\s*"AmenityItem"[^{}]*?"available"\s*:\s*true[^{}]*?"title"\s*:\s*"([^"]+)"',
            chunk,
        ):
            amenity_titles.append(am.group(1))
        for am2 in re.finditer(
            r'"__typename"\s*:\s*"AmenityItem"[^{}]*?"title"\s*:\s*"([^"]+)"[^{}]*?"available"\s*:\s*true',
            chunk,
        ):
            amenity_titles.append(am2.group(1))

        try:
            parsed = json.loads(chunk)

            def walk(n: Any) -> None:
                nonlocal sharing_title, sharing_prop_type, person_capacity, sharing_image
                if isinstance(n, list):
                    for item in n:
                        walk(item)
                    return
                if not isinstance(n, dict):
                    return
                if n.get("__typename") == "PdpSharingConfig":
                    if isinstance(n.get("title"), str):
                        sharing_title = n["title"]
                    if isinstance(n.get("propertyType"), str):
                        sharing_prop_type = n["propertyType"]
                    if isinstance(n.get("personCapacity"), int):
                        person_capacity = n["personCapacity"]
                    if isinstance(n.get("imageUrl"), str):
                        sharing_image = n["imageUrl"]
                for v in n.values():
                    walk(v)

            walk(parsed)
        except ValueError:
            pass

    counts = _parse_room_counts(f"{sharing_title} · {og_title}")
    bedrooms = counts["bedrooms"] if counts["bedrooms"] is not None else 1
    prop_type = _map_property_type(f"{sharing_prop_type} {og_title}", bedrooms)
    og_header = re.sub(r"\s*-\s*Airbnb.*$", "", og_title.split("·")[0], flags=re.IGNORECASE).strip()
    name = (og_desc or og_header or f"Airbnb Listing #{room_id}").strip()
    photo_url = (
        sharing_image
        if sharing_image and sharing_image.startswith("https://")
        else (og_image if og_image and og_image.startswith("https://") else None)
    )
    return {
        "roomId": room_id,
        "airbnbUrl": airbnb_url,
        "name": name,
        "photoUrl": photo_url,
        "propertyType": prop_type,
        "bedrooms": 0 if prop_type == "studio" else bedrooms,
        "bathrooms": counts["bathrooms"],
        "guestCapacity": person_capacity if person_capacity is not None else counts["guests"],
        "amenities": _map_amenity_titles(amenity_titles),
        "latitude": latitude,
        "longitude": longitude,
    }


def _reverse_geocode_us_check(client: httpx.Client, lat: float, lng: float) -> dict[str, Any]:
    try:
        resp = client.get(
            f"https://nominatim.openstreetmap.org/reverse?format=jsonv2&lat={lat:.5f}&lon={lng:.5f}",
            headers={"User-Agent": "MoishaCompetitorMonitor/1.0", "Accept": "application/json"},
        )
        if resp.status_code == 200:
            data = resp.json()
            addr = (data.get("address") if isinstance(data, dict) else None) or {}
            cc = (addr.get("country_code") or "").lower()
            if cc and cc != "us":
                return {"isUs": False}
            iso_lvl = addr.get("ISO3166-2-lvl4") or ""
            iso_state = iso_lvl[3:] if iso_lvl.startswith("US-") else ""
            state = iso_state or US_STATE_NAMES.get((addr.get("state") or "").lower()) or addr.get("state") or "US"
            county_clean = re.sub(r"\s+County$", "", addr.get("county") or "", flags=re.IGNORECASE)
            city = addr.get("city") or addr.get("town") or addr.get("village") or county_clean or ""
            zip_code = (addr.get("postcode") or "")[:5]
            sub = addr.get("neighbourhood") or addr.get("suburb") or ""
            street = addr.get("road") or sub
            address = ", ".join(p for p in (street, city, state, zip_code) if p) or f"{city}, {state}".strip(", ")
            neighborhood = ", ".join(p for p in (sub or city, state) if p) or f"{city}, {state}".strip(", ")
            return {
                "isUs": True,
                "address": address or "United States",
                "city": city or "United States",
                "state": state,
                "zipCode": zip_code,
                "neighborhood": neighborhood or "Local Neighborhood",
            }
    except Exception:
        pass

    if not _is_likely_us_coordinates(lat, lng):
        return {"isUs": False}
    return {
        "isUs": True,
        "address": f"US ({lat:.3f}, {lng:.3f})",
        "city": "United States",
        "state": "US",
        "zipCode": "",
        "neighborhood": "Local Neighborhood",
    }


def ingest_airbnb_listing_from_url(
    raw_url: str,
    *,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    parsed = parse_airbnb_listing_url(raw_url)
    if not parsed or not parsed[1]:
        return {
            "ok": False,
            "code": "INVALID_URL",
            "error": "Please enter a public Airbnb listing link (e.g. https://www.airbnb.com/rooms/31249608).",
        }
    _, room_id = parsed
    own_client = http_client is None
    client = http_client or httpx.Client(timeout=9.0)
    try:
        core = _fetch_public_airbnb_room_core(client, room_id)
        if not core or core["latitude"] is None or core["longitude"] is None:
            return {
                "ok": False,
                "code": "UPSTREAM_UNAVAILABLE",
                "error": "Could not read that public Airbnb listing right now. Provide address/ZIP and bedroom count to register manually.",
            }

        geo = _reverse_geocode_us_check(client, core["latitude"], core["longitude"])
        if not geo.get("isUs"):
            return {"ok": False, "code": "NON_US", "error": US_ONLY_ERROR_MESSAGE}

        slug = "--".join(p for p in (geo["city"], geo["state"]) if p) or "United-States"
        micro_cards = _fetch_bounding_box_cards(client, lat=core["latitude"], lng=core["longitude"], delta=0.002)
        comp_cards = _fetch_bounding_box_cards(
            client,
            slug=slug,
            lat=core["latitude"],
            lng=core["longitude"],
            delta=0.014,
            property_type=core["propertyType"],
            bedrooms=core["bedrooms"],
        )

        host_price = next(
            (c["nightlyPrice"] for c in (*micro_cards, *comp_cards) if c["roomId"] == room_id),
            None,
        )
        if host_price is None:
            start_dt = datetime.now(timezone.utc) + timedelta(days=21)
            end_dt = start_dt + timedelta(days=2)
            dated = _fetch_bounding_box_cards(
                client,
                lat=core["latitude"],
                lng=core["longitude"],
                delta=0.002,
                check_in=start_dt.strftime("%Y-%m-%d"),
                check_out=end_dt.strftime("%Y-%m-%d"),
            )
            host_price = next((c["nightlyPrice"] for c in dated if c["roomId"] == room_id), None)

        now_iso = _now_iso()
        yesterday_iso = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat().replace("+00:00", "Z")
        prop = HostProperty(
            id=f"prop-{room_id}",
            airbnbUrl=core["airbnbUrl"],
            airbnbRoomId=room_id,
            name=core["name"],
            address=geo["address"],
            city=geo["city"],
            state=geo["state"],
            zipCode=geo["zipCode"],
            neighborhood=geo["neighborhood"],
            latitude=core["latitude"],
            longitude=core["longitude"],
            propertyType=core["propertyType"],
            bedrooms=core["bedrooms"],
            bathrooms=core["bathrooms"],
            guestCapacity=core["guestCapacity"],
            nightlyPrice=host_price,
            photoUrl=core["photoUrl"],
            amenities=core["amenities"],
            createdAt=now_iso,
        )

        competitors: list[CompetitorListing] = []
        price_changes: list[PriceChangeEvent] = []
        added_ids = {room_id}

        for card in comp_cards:
            cid = card["roomId"]
            if cid in added_ids or len(competitors) >= 10:
                continue
            added_ids.add(cid)
            beds = card["bedrooms"] if card["bedrooms"] is not None else core["bedrooms"]
            prev = card["originalNightlyPrice"]
            comp = CompetitorListing(
                id=f"airbnb-{cid}",
                airbnbUrl=f"https://www.airbnb.com/rooms/{cid}",
                airbnbRoomId=cid,
                name=card["name"],
                propertyType=card["propertyType"],
                bedrooms=beds,
                bathrooms=card["bathrooms"],
                nightlyPrice=card["nightlyPrice"],
                previousPrice=prev,
                photoUrl=card["photoUrl"],
                locationNote=card["headerTitle"] or f"Near {geo['neighborhood']}",
                lastCheckedAt=now_iso,
                priceHistory=(
                    [
                        PriceSnapshot(price=prev, recordedAt=yesterday_iso),
                        PriceSnapshot(price=card["nightlyPrice"], recordedAt=now_iso),
                    ]
                    if prev
                    else [PriceSnapshot(price=card["nightlyPrice"], recordedAt=now_iso)]
                ),
            )
            competitors.append(comp)
            if prev and prev != card["nightlyPrice"]:
                delta_amt = card["nightlyPrice"] - prev
                pct = round((delta_amt / prev) * 100, 1)
                price_changes.append(
                    PriceChangeEvent(
                        id=f"chg-{cid}-{int(time.time() * 1000)}",
                        competitorId=comp.id,
                        competitorName=comp.name,
                        competitorPhotoUrl=comp.photoUrl,
                        airbnbUrl=comp.airbnbUrl,
                        bedrooms=comp.bedrooms,
                        propertyType=comp.propertyType,
                        previousPrice=prev,
                        newPrice=card["nightlyPrice"],
                        deltaAmount=delta_amt,
                        percentChange=pct,
                        changedAt=now_iso,
                    )
                )

        return {"ok": True, "property": prop, "competitors": competitors, "priceChanges": price_changes}
    finally:
        if own_client:
            client.close()


# ---------------------------------------------------------------------------
# Prototype Seed Data (H St Corridor, Washington, DC 20002)
# ---------------------------------------------------------------------------


def create_prototype_monitoring_state() -> MonitoringState:
    now = datetime.now(timezone.utc)
    today_iso = (now - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    yday_iso = (now - timedelta(hours=26)).isoformat().replace("+00:00", "Z")
    two_days_iso = (now - timedelta(hours=50)).isoformat().replace("+00:00", "Z")
    search_url = "https://www.airbnb.com/s/20002--Washington--DC/homes?min_bedrooms=3&max_bedrooms=3"

    competitors = [
        CompetitorListing(
            id="proto-h-st-firepit",
            airbnbUrl=search_url,
            name="Row home with a fire pit near H St",
            propertyType="entire_home",
            bedrooms=3,
            bathrooms=2.5,
            guestCapacity=8,
            nightlyPrice=183,
            previousPrice=220,
            locationNote="0.2 mi · Near H St NE",
            amenities=["wifi", "kitchen", "patio", "washer_dryer"],
            lastCheckedAt=today_iso,
            priceHistory=[
                PriceSnapshot(price=220, recordedAt=two_days_iso),
                PriceSnapshot(price=183, recordedAt=today_iso),
            ],
        ),
        CompetitorListing(
            id="proto-g-st-capitol",
            airbnbUrl=search_url,
            name="G St NE Classic Capitol Rowhouse",
            propertyType="entire_home",
            bedrooms=3,
            bathrooms=2.0,
            guestCapacity=6,
            nightlyPrice=206,
            previousPrice=225,
            locationNote="0.4 mi · G St NE",
            amenities=["wifi", "kitchen", "workspace"],
            lastCheckedAt=today_iso,
            priceHistory=[
                PriceSnapshot(price=225, recordedAt=two_days_iso),
                PriceSnapshot(price=206, recordedAt=today_iso),
            ],
        ),
        CompetitorListing(
            id="proto-union-market-3br",
            airbnbUrl=search_url,
            name="Union Market Modern 3BR Townhome",
            propertyType="entire_home",
            bedrooms=3,
            bathrooms=2.5,
            guestCapacity=6,
            nightlyPrice=229,
            locationNote="0.3 mi · Morse St NE",
            amenities=["wifi", "kitchen", "free_parking", "washer_dryer"],
            lastCheckedAt=today_iso,
            priceHistory=[PriceSnapshot(price=229, recordedAt=yday_iso)],
        ),
        CompetitorListing(
            id="proto-atlas-3br",
            airbnbUrl=search_url,
            name="Atlas District Renovated 3BR Home",
            propertyType="entire_home",
            bedrooms=3,
            bathrooms=3.0,
            guestCapacity=7,
            nightlyPrice=243,
            locationNote="0.4 mi · Maryland Ave NE",
            amenities=["wifi", "kitchen", "patio", "washer_dryer"],
            lastCheckedAt=today_iso,
            priceHistory=[PriceSnapshot(price=243, recordedAt=yday_iso)],
        ),
        CompetitorListing(
            id="proto-15th-st-corner",
            airbnbUrl=search_url,
            name="15th St NE Corner Rowhouse w/ Patio",
            propertyType="entire_home",
            bedrooms=3,
            bathrooms=2.5,
            guestCapacity=6,
            nightlyPrice=247,
            previousPrice=232,
            locationNote="0.3 mi · 15th & Benning NE",
            amenities=["wifi", "kitchen", "free_parking", "patio"],
            lastCheckedAt=today_iso,
            priceHistory=[
                PriceSnapshot(price=232, recordedAt=two_days_iso),
                PriceSnapshot(price=247, recordedAt=today_iso),
            ],
        ),
        CompetitorListing(
            id="proto-secondary-2br",
            airbnbUrl="https://www.airbnb.com/s/20002--Washington--DC/homes",
            name="Trinidad 2BR Brick Rowhome + Den",
            propertyType="entire_home",
            bedrooms=2,
            bathrooms=2.0,
            guestCapacity=5,
            nightlyPrice=192,
            locationNote="0.2 mi · Penn St NE",
            amenities=["wifi", "kitchen"],
            lastCheckedAt=today_iso,
            priceHistory=[PriceSnapshot(price=192, recordedAt=yday_iso)],
        ),
        CompetitorListing(
            id="proto-excluded-studio",
            airbnbUrl="https://www.airbnb.com/s/20002--Washington--DC/homes",
            name="Queen St NE Sunny Garden Studio",
            propertyType="studio",
            bedrooms=0,
            bathrooms=1.0,
            guestCapacity=2,
            nightlyPrice=138,
            locationNote="Studio on Airbnb map",
            amenities=["wifi"],
            lastCheckedAt=today_iso,
            priceHistory=[PriceSnapshot(price=138, recordedAt=yday_iso)],
        ),
    ]

    changes = [
        PriceChangeEvent(
            id="proto-chg-1",
            competitorId="proto-h-st-firepit",
            competitorName="Row home with a fire pit near H St",
            airbnbUrl=search_url,
            bedrooms=3,
            propertyType="entire_home",
            previousPrice=220,
            newPrice=183,
            deltaAmount=-37,
            percentChange=-16.8,
            changedAt=today_iso,
        ),
        PriceChangeEvent(
            id="proto-chg-2",
            competitorId="proto-g-st-capitol",
            competitorName="G St NE Classic Capitol Rowhouse",
            airbnbUrl=search_url,
            bedrooms=3,
            propertyType="entire_home",
            previousPrice=225,
            newPrice=206,
            deltaAmount=-19,
            percentChange=-8.4,
            changedAt=today_iso,
        ),
        PriceChangeEvent(
            id="proto-chg-3",
            competitorId="proto-15th-st-corner",
            competitorName="15th St NE Corner Rowhouse w/ Patio",
            airbnbUrl=search_url,
            bedrooms=3,
            propertyType="entire_home",
            previousPrice=232,
            newPrice=247,
            deltaAmount=15,
            percentChange=6.5,
            changedAt=yday_iso,
        ),
    ]

    prop = HostProperty(
        id="proto-host-dc-20002",
        airbnbUrl=search_url,
        name="H St Corridor Brick Rowhouse",
        address="1114 Florida Ave NE, Washington, DC 20002",
        city="Washington",
        state="DC",
        zipCode="20002",
        neighborhood="H St / Near Northeast, DC",
        latitude=38.9036,
        longitude=-76.9905,
        propertyType="entire_home",
        bedrooms=3,
        bathrooms=2.5,
        guestCapacity=6,
        nightlyPrice=245,
        amenities=["wifi", "kitchen", "washer_dryer", "patio", "workspace"],
        createdAt=two_days_iso,
    )

    return MonitoringState(
        isPrototype=True,
        property=prop,
        competitors=competitors,
        priceChanges=changes,
        lastCheckedAt=today_iso,
        previousCheckAt=yday_iso,
        lastCheckChangesCount=2,
        emailConfig=EmailAlertConfig(email="", enabled=False),
    )


# ---------------------------------------------------------------------------
# Stateful Moisha Service (Persistent Server Store + iMessage Formatters)
# ---------------------------------------------------------------------------


class MoishaService:
    """High-level stateful Moisha engine backed by atomic JSON persistence."""

    def __init__(
        self,
        state_path: Path,
        *,
        allow_network: bool = True,
        http_client: httpx.Client | None = None,
    ) -> None:
        self._state_path = Path(state_path)
        self._allow_network = allow_network
        self._http_client = http_client

    @property
    def state_path(self) -> Path:
        return self._state_path

    def load_state(self) -> MonitoringState:
        if not self._state_path.exists():
            return MonitoringState()
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
            return MonitoringState.model_validate(raw)
        except Exception:
            return MonitoringState()

    def save_state(self, state: MonitoringState) -> None:
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._state_path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(state.model_dump(mode="json"), indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, self._state_path)

    def seed_demo_state(self) -> MonitoringState:
        state = create_prototype_monitoring_state()
        self.save_state(state)
        return state

    def register_property(
        self,
        *,
        airbnb_url: str = "https://www.airbnb.com",
        address_or_zip: str | None = None,
        name: str | None = None,
        bedrooms: int | None = None,
        nightly_price: int | None = None,
        property_type: PropertyType = "entire_home",
        bathrooms: float | None = None,
        guest_capacity: int | None = None,
        amenities: list[str] | None = None,
    ) -> tuple[bool, str]:
        parsed_url = parse_airbnb_listing_url(airbnb_url)
        if not parsed_url:
            return False, "Please provide a valid Airbnb URL (e.g. https://www.airbnb.com/rooms/12345678)."
        clean_url, room_id = parsed_url

        # If a room link is provided and network is enabled without manual address override, try live ingestion first
        if room_id and self._allow_network and not address_or_zip:
            ingested = ingest_airbnb_listing_from_url(clean_url, http_client=self._http_client)
            if ingested.get("ok"):
                prop: HostProperty = ingested["property"]
                if name:
                    prop = prop.model_copy(update={"name": name.strip()})
                if nightly_price is not None and nightly_price > 0:
                    prop = prop.model_copy(update={"nightlyPrice": round(nightly_price)})
                if bedrooms is not None:
                    prop = prop.model_copy(update={"bedrooms": bedrooms})
                state = MonitoringState(
                    isPrototype=False,
                    property=prop,
                    competitors=ingested["competitors"],
                    priceChanges=ingested["priceChanges"],
                    lastCheckedAt=_now_iso(),
                    previousCheckAt=None,
                    lastCheckChangesCount=len(ingested["priceChanges"]),
                )
                self.save_state(state)
                return True, self.format_overview_report(state)
            if ingested.get("code") == "NON_US":
                return False, str(ingested["error"])

        if not address_or_zip:
            return (
                False,
                "Please include a US property address or 5-digit ZIP code and bedroom count to register your listing.",
            )

        loc = validate_and_resolve_us_location(
            address_or_zip,
            http_client=self._http_client,
            allow_network=self._allow_network,
        )
        if not loc.get("ok"):
            return False, str(loc.get("error") or US_ONLY_ERROR_MESSAGE)

        effective_beds = 0 if property_type == "studio" else (bedrooms if bedrooms is not None else 1)
        clean_amenities = [a for a in (amenities or []) if a in VALID_AMENITIES]
        prop_name = (name or "").strip() or (
            f"{loc['city']} Studio" if property_type == "studio" else f"{loc['city']} {effective_beds}BR {PROPERTY_TYPE_LABELS[property_type]}"
        )
        prop = HostProperty(
            id=f"prop-{room_id}" if room_id else f"prop-{uuid.uuid4().hex[:8]}",
            airbnbUrl=clean_url,
            airbnbRoomId=room_id,
            name=prop_name,
            address=loc["formattedAddress"],
            city=loc["city"],
            state=loc["state"],
            zipCode=loc["zipCode"],
            neighborhood=loc["neighborhood"],
            latitude=loc["latitude"],
            longitude=loc["longitude"],
            propertyType=property_type,
            bedrooms=effective_beds,
            bathrooms=bathrooms,
            guestCapacity=guest_capacity,
            nightlyPrice=round(nightly_price) if nightly_price and nightly_price > 0 else None,
            amenities=clean_amenities,
            createdAt=_now_iso(),
        )
        existing = self.load_state()
        keep_comps = [] if existing.isPrototype else existing.competitors
        keep_changes = [] if existing.isPrototype else existing.priceChanges
        new_state = MonitoringState(
            isPrototype=False,
            property=prop,
            competitors=keep_comps,
            priceChanges=keep_changes,
            lastCheckedAt=existing.lastCheckedAt if keep_comps else None,
            previousCheckAt=existing.previousCheckAt if keep_comps else None,
            lastCheckChangesCount=0,
        )
        self.save_state(new_state)
        search_link = build_comparable_airbnb_search_url(prop)
        return (
            True,
            f"Registered '{prop.name}' ({prop.bedrooms}BR {PROPERTY_TYPE_LABELS[prop.propertyType].lower()} in {prop.neighborhood}"
            + (f", ${prop.nightlyPrice}/night" if prop.nightlyPrice else "")
            + f").\nComparable Airbnb search: {search_link}\n\n"
            + self.format_overview_report(new_state),
        )

    def update_my_price(self, nightly_price: int | float) -> tuple[bool, str]:
        state = self.load_state()
        if not state.property:
            return False, "No host property registered yet. Register your US Airbnb listing first."
        if nightly_price <= 0:
            return False, "Nightly price must be a positive dollar amount."
        updated_prop = state.property.model_copy(update={"nightlyPrice": round(float(nightly_price))})
        next_state = state.model_copy(update={"property": updated_prop, "isPrototype": False})
        self.save_state(next_state)
        return True, self.format_overview_report(next_state)

    def add_competitor(
        self,
        *,
        name: str | None = None,
        nightly_price: int | float | None = None,
        bedrooms: int | None = None,
        property_type: PropertyType = "entire_home",
        airbnb_url: str | None = None,
        bathrooms: float | None = None,
        guest_capacity: int | None = None,
        location_note: str | None = None,
        amenities: list[str] | None = None,
        pasted_search_text: str | None = None,
    ) -> tuple[bool, str]:
        state = self.load_state()
        if not state.property:
            return False, "Register your own US property first before adding competitors."

        now_iso = _now_iso()
        if pasted_search_text and pasted_search_text.strip():
            parsed_cards = parse_pasted_airbnb_search_text(pasted_search_text)
            if not parsed_cards:
                return False, "Could not find Airbnb price lines (e.g. '$215 per night') in the pasted text."
            added_Summaries: list[str] = []
            comps = list(state.competitors)
            for card in parsed_cards:
                comp = CompetitorListing(
                    id=f"comp-{uuid.uuid4().hex[:8]}",
                    airbnbUrl=build_comparable_airbnb_search_url(state.property),
                    name=card["name"],
                    propertyType=card["propertyType"],
                    bedrooms=card["bedrooms"],
                    bathrooms=card["bathrooms"],
                    nightlyPrice=card["nightlyPrice"],
                    lastCheckedAt=now_iso,
                    priceHistory=[PriceSnapshot(price=card["nightlyPrice"], recordedAt=now_iso)],
                )
                comps.append(comp)
                ev = evaluate_competitor_match(state.property, comp)
                added_Summaries.append(f"• {comp.name} (${comp.nightlyPrice}/nt, {comp.bedrooms}BR) -> {ev.tier}")
            next_state = state.model_copy(update={"competitors": comps, "isPrototype": False, "lastCheckedAt": now_iso})
            self.save_state(next_state)
            return (
                True,
                f"Imported {len(parsed_cards)} listing(s):\n"
                + "\n".join(added_Summaries)
                + "\n\n"
                + self.format_overview_report(next_state),
            )

        if nightly_price is None or nightly_price <= 0:
            return False, "Please provide a positive `nightly_price` (or `pasted_search_text`) for the competitor."

        clean_url = build_comparable_airbnb_search_url(state.property)
        room_id: str | None = None
        if airbnb_url:
            parsed_u = parse_airbnb_listing_url(airbnb_url)
            if not parsed_u:
                return False, "Competitor URL must be a valid Airbnb URL."
            clean_url, room_id = parsed_u

        eff_beds = 0 if property_type == "studio" else (bedrooms if bedrooms is not None else state.property.bedrooms)
        comp_name = (name or "").strip() or f"{eff_beds}BR {PROPERTY_TYPE_LABELS[property_type]} (${round(float(nightly_price))}/nt)"
        clean_amenities = [a for a in (amenities or []) if a in VALID_AMENITIES]

        comp = CompetitorListing(
            id=f"airbnb-{room_id}" if room_id else f"comp-{uuid.uuid4().hex[:8]}",
            airbnbUrl=clean_url,
            airbnbRoomId=room_id,
            name=comp_name,
            propertyType=property_type,
            bedrooms=eff_beds,
            bathrooms=bathrooms,
            guestCapacity=guest_capacity,
            nightlyPrice=round(float(nightly_price)),
            locationNote=location_note,
            amenities=clean_amenities,
            lastCheckedAt=now_iso,
            priceHistory=[PriceSnapshot(price=round(float(nightly_price)), recordedAt=now_iso)],
        )
        ev = evaluate_competitor_match(state.property, comp)
        comps = [c for c in state.competitors if c.id != comp.id] + [comp]
        next_state = state.model_copy(update={"competitors": comps, "isPrototype": False, "lastCheckedAt": now_iso})
        self.save_state(next_state)
        return (
            True,
            f"Added '{comp.name}' (${comp.nightlyPrice}/night) — classified as {ev.tier.upper()} ({ev.matchReason}).\n\n"
            + self.format_overview_report(next_state),
        )

    def check_prices(
        self,
        *,
        observed_prices: dict[str, int | float] | None = None,
    ) -> tuple[bool, str]:
        state = self.load_state()
        if not state.property:
            return False, "No host property registered yet. Register your US Airbnb listing first."
        if not state.competitors:
            return False, "No competitors are being monitored yet. Add competitors first."

        merged_observed: dict[str, int | float] = {}
        # Live neighborhood map check when coordinates + airbnbRoomIds are available
        if (
            self._allow_network
            and state.property.latitude is not None
            and state.property.longitude is not None
            and any(c.airbnbRoomId for c in state.competitors)
        ):
            own_client = self._http_client is None
            client = self._http_client or httpx.Client(timeout=9.0)
            try:
                slug = "--".join(p for p in (state.property.city, state.property.state) if p) or "United-States"
                cards = _fetch_bounding_box_cards(
                    client,
                    slug=slug,
                    lat=state.property.latitude,
                    lng=state.property.longitude,
                    delta=0.016,
                    property_type=state.property.propertyType,
                    bedrooms=state.property.bedrooms,
                )
                by_room = {c["roomId"]: c["nightlyPrice"] for c in cards}
                for comp in state.competitors:
                    if comp.airbnbRoomId and comp.airbnbRoomId in by_room:
                        merged_observed[comp.id] = by_room[comp.airbnbRoomId]
            finally:
                if own_client:
                    client.close()

        # Also match user-supplied observed prices by competitor ID or case-insensitive name substring
        if observed_prices:
            for key, price_val in observed_prices.items():
                key_low = key.strip().lower()
                for comp in state.competitors:
                    if comp.id.lower() == key_low or key_low in comp.name.lower():
                        merged_observed[comp.id] = price_val
                        break

        next_state, detected = record_price_check(state, merged_observed)
        self.save_state(next_state)

        if not detected:
            return (
                True,
                f"Checked {len(next_state.competitors)} monitored listing(s): no rate changes detected since last check.\n\n"
                + self.format_overview_report(next_state),
            )

        lines = [f"Detected {len(detected)} competitor price change(s):"]
        for chg in detected:
            sign = "+" if chg.deltaAmount > 0 else ""
            lines.append(
                f"• {chg.competitorName} ({chg.bedrooms}BR): "
                f"${chg.previousPrice} -> ${chg.newPrice}/night ({sign}{chg.percentChange}%)"
            )
        lines.append("")
        lines.append(self.format_overview_report(next_state))
        return True, "\n".join(lines)

    def format_overview_report(self, state: MonitoringState | None = None) -> str:
        st = state or self.load_state()
        if not st.property:
            return (
                "No property registered in Moisha yet. "
                "Send your US Airbnb URL (or US address/ZIP + bedroom count + nightly rate) to start monitoring."
            )

        prop = st.property
        parts = partition_competitors(prop, st.competitors)
        overview = compute_market_overview(
            prop,
            parts["primary"],
            st.priceChanges,
            st.previousCheckAt,
            st.lastCheckChangesCount,
        )

        my_rate_str = f"${prop.nightlyPrice}/night" if prop.nightlyPrice is not None else "unset"
        header = (
            f"Property: {prop.name} ({prop.bedrooms}BR {PROPERTY_TYPE_LABELS[prop.propertyType].lower()}, "
            f"{prop.neighborhood}) — Your rate: {my_rate_str}"
        )
        if st.isPrototype:
            header = "[Demo Dataset] " + header

        lines = [header]
        if overview.comparableCount == 0:
            lines.append(overview.actionSummary)
            if parts["secondary"]:
                lines.append(f"Secondary (±1 BR) listings tracked: {len(parts['secondary'])}")
            if parts["excluded"]:
                lines.append(f"Excluded non-comparable listings (studios/other sizes): {len(parts['excluded'])}")
            return "\n".join(lines)

        range_str = (
            f"${overview.cheapestComparable.nightlyPrice}–${overview.mostExpensiveComparable.nightlyPrice}/night"
            if overview.cheapestComparable and overview.mostExpensiveComparable
            else "n/a"
        )
        lines.append(
            f"Market Benchmark ({overview.comparableCount} primary {prop.bedrooms}BR comps): "
            f"${overview.competitorAveragePrice}/night avg (range {range_str})"
        )
        lines.append(f"Status [{overview.actionState}]: {overview.actionSummary}")

        top_comps = parts["primary"][:5]
        lines.append("Top Primary Comps:")
        for idx, ev in enumerate(top_comps, start=1):
            c = ev.listing
            prev_note = (
                f" (was ${c.previousPrice})"
                if c.previousPrice and c.previousPrice != c.nightlyPrice
                else ""
            )
            lines.append(f"{idx}. {c.name}: ${c.nightlyPrice}/night{prev_note} [{ev.matchReason}]")

        if parts["secondary"] or parts["excluded"]:
            lines.append(
                f"Filtered tiers: {len(parts['secondary'])} secondary (±1 BR), "
                f"{len(parts['excluded'])} excluded (studios/rooms/other sizes)"
            )
        return "\n".join(lines)

    def format_price_changes_report(self, limit: int = 10) -> str:
        st = self.load_state()
        if not st.property:
            return "No property registered in Moisha yet."
        if not st.priceChanges:
            return f"No competitor price changes recorded yet for {st.property.name}."

        capped = st.priceChanges[: max(1, min(limit, 25))]
        lines = [f"Recent Competitor Price Changes near {st.property.name} ({len(capped)} shown):"]
        for chg in capped:
            sign = "+" if chg.deltaAmount > 0 else ""
            lines.append(
                f"• {chg.competitorName} ({chg.bedrooms}BR): "
                f"${chg.previousPrice} -> ${chg.newPrice}/night ({sign}{chg.percentChange}%) "
                f"[{chg.changedAt[:16].replace('T', ' ')} UTC]"
            )
        return "\n".join(lines)
