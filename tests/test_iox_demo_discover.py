"""IOX demo discovery contract, using the example responses IOX sent (synthetic offer, redacted signature)."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from oasis_imessage.iox_client import DemoDiscoverIoxClient, IoxError
from oasis_imessage.shop_flow import SessionStore, ShopFlow

MATCH = {"mode": "demo", "outcome": "match", "offers": [{
    "offerId": "off_demo_example", "productSku": "DEMO-1001", "title": "Demo camp stove",
    "offerPrice": 89.99, "basePrice": 89.99, "expiresAt": "2027-01-10T18:43:38.166Z",
    "delivery": {"wallet": False, "checkout": True}, "keyId": "plat_1",
    "issuer": "Cairn Blue on behalf of merchant mrc_cairn_demo", "signature": "a" * 64,
}]}
NO_MATCH = {"mode": "demo", "outcome": "no_match", "offers": []}


def client(body: dict, seen: list | None = None, status: int = 200, tz: str = "UTC") -> DemoDiscoverIoxClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return httpx.Response(status, json=body)

    return DemoDiscoverIoxClient("https://iox.invalid", "read-only-token", event_tz=tz, transport=httpx.MockTransport(handler))


def test_request_matches_iox_example() -> None:
    seen: list[httpx.Request] = []
    client(NO_MATCH, seen).match_intent("camp stove", {})
    req = seen[0]
    assert req.method == "GET" and req.url.path == "/demo/discover"
    assert req.url.params["intent"] == "camp stove"
    assert req.headers["authorization"] == "Bearer read-only-token"


def test_match_maps_only_returned_fields() -> None:
    result = client(MATCH).match_intent("camp stove", {})
    offer = result.offer
    assert result.status == "match" and offer is not None
    assert offer.offer_id == "off_demo_example" and offer.item_title == "Demo camp stove"
    assert offer.price_display == "$89.99"  # IOX prices are USD only
    assert offer.claim_cutoff == "Jan 10, 2027 6:43 PM UTC"
    assert offer.version == "a" * 64
    assert offer.pickup_location is None and offer.merchant_name is None  # not in IOX response


def test_expiry_shown_in_event_timezone() -> None:
    assert client(MATCH, tz="America/New_York").match_intent("x", {}).offer.claim_cutoff == "Jan 10, 2027 1:43 PM EST"


def test_discount_shown_when_base_price_higher() -> None:
    body = {**MATCH, "offers": [{**MATCH["offers"][0], "offerPrice": 59.99, "basePrice": 89.99}]}
    assert client(body).match_intent("x", {}).offer.price_display == "$59.99 (was $89.99)"


def test_no_match() -> None:
    assert client(NO_MATCH).match_intent("ceramic mug", {}).status == "no_match"


def test_errors_are_safe() -> None:
    with pytest.raises(IoxError, match="HTTP 401"):
        client({}, status=401).match_intent("x", {})
    with pytest.raises(IoxError):
        client({"outcome": "weird"}).match_intent("x", {})
    with pytest.raises(IoxError, match="not part"):
        client(MATCH).claim_offer("o", "v", "k")


def test_end_to_end_reply_text(tmp_path: Path) -> None:
    flow = ShopFlow(client(MATCH), SessionStore(tmp_path / "s.json"), id_salt="x")
    reply = flow.handle("I need a camp stove", thread_id="t1")
    assert reply == "(IOX demo) Demo camp stove"  # title only: no synthetic price, expiry or signing metadata
    for leak in ("89.99", "$", "2027", "signature", "a" * 10, "plat_1", "Cairn Blue", "DEMO-1001", "Pickup"):
        assert leak not in reply

    no = ShopFlow(client(NO_MATCH), SessionStore(tmp_path / "n.json"), id_salt="x")
    assert no.handle("ceramic mug", thread_id="t1") == "(IOX demo) I couldn't find a live offer for that right now."


def test_phone_number_not_sent_in_query(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []
    ShopFlow(client(NO_MATCH, seen), SessionStore(tmp_path / "s.json"), id_salt="x").handle(
        "camp stove, call 917 555 0123", thread_id="t1")
    assert "5550123" not in str(seen[0].url)


def test_free_and_thousands() -> None:
    free = {**MATCH, "offers": [{**MATCH["offers"][0], "offerPrice": 0, "basePrice": 0}]}
    assert client(free).match_intent("x", {}).offer.price_display == "Free"
    big = {**MATCH, "offers": [{**MATCH["offers"][0], "offerPrice": 1250, "basePrice": 1250}]}
    assert client(big).match_intent("x", {}).offer.price_display == "$1,250.00"


# ---- IOX hosted HTTP discovery test plan (Home Tour / ceramic mug) ------------------------
HOME_TOUR = {"mode": "demo", "outcome": "match", "offers": [{"offerId": "ofr_HOMETOURDEMO1", "title": "Home Tour (demo)"}]}
ALLOWED = ("Home Tour", "ceramic mug")


def test_home_tour_match_without_price_renders_title_only(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []
    flow = ShopFlow(client(HOME_TOUR, seen), SessionStore(tmp_path / "s.json"), id_salt="x", allowed_intents=ALLOWED)
    reply = flow.handle("home tour", thread_id="t1")
    assert reply == "(IOX demo) Home Tour (demo)"
    assert flow.last_result == {"sent_to_iox": True, "outcome": "match", "offer_id": "ofr_HOMETOURDEMO1"}
    assert seen[0].url.params["intent"] == "Home Tour"  # canonical synthetic phrase, not the raw message
    for word in ("Pickup", "CLAIM", "ticket", "checkout", "Wallet"):
        assert word not in reply


def test_only_synthetic_phrases_reach_iox(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []
    flow = ShopFlow(client(HOME_TOUR, seen), SessionStore(tmp_path / "s.json"), id_salt="x", allowed_intents=ALLOWED)
    reply = flow.handle("I'm looking for a print, call 917 555 0123", thread_id="t1")
    assert seen == [] and flow.last_result == {"sent_to_iox": False}
    assert "Home Tour, ceramic mug" in reply


def test_ceramic_mug_no_match(tmp_path: Path) -> None:
    flow = ShopFlow(client(NO_MATCH), SessionStore(tmp_path / "s.json"), id_salt="x", allowed_intents=ALLOWED)
    assert flow.handle("Ceramic mug.", thread_id="t1") == "(IOX demo) I couldn't find a live offer for that right now."
    assert flow.last_result["outcome"] == "no_match"


def test_401_is_not_reported_as_no_match(tmp_path: Path) -> None:
    flow = ShopFlow(client({}, status=401), SessionStore(tmp_path / "s.json"), id_salt="x", allowed_intents=ALLOWED)
    reply = flow.handle("Home Tour", thread_id="t1")
    assert "didn't accept our access" in reply and "couldn't find a live offer" not in reply
    assert flow.last_result == {"sent_to_iox": True, "error": "auth", "http_status": 401}



def test_400_asks_for_short_phrase_not_no_match(tmp_path: Path) -> None:
    flow = ShopFlow(client({}, status=400), SessionStore(tmp_path / "s.json"), id_salt="x")
    reply = flow.handle("camp stove", thread_id="t1")
    assert "short request" in reply and "couldn't find" not in reply
    assert flow.last_result == {"sent_to_iox": True, "error": "bad_request", "http_status": 400}


def test_overlong_or_blank_intent_never_sent(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []
    flow = ShopFlow(client(NO_MATCH, seen), SessionStore(tmp_path / "s.json"), id_salt="x")
    assert "short request" in flow.handle("x" * 251, thread_id="t1")
    assert "short request" in flow.handle("   ", thread_id="t1")
    assert seen == []


@pytest.mark.parametrize("status", [404, 500, 502])
def test_other_status_is_a_test_failure(tmp_path: Path, status: int) -> None:
    flow = ShopFlow(client({}, status=status), SessionStore(tmp_path / "s.json"), id_salt="x")
    assert "can't reach the offers system" in flow.handle("camp stove", thread_id="t1")
    assert flow.last_result == {"sent_to_iox": True, "error": "test_failure", "http_status": status}


def test_invalid_json_and_odd_outcomes_are_failures() -> None:
    def bad_json(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>")

    c = DemoDiscoverIoxClient("https://iox.invalid", "t", transport=httpx.MockTransport(bad_json))
    with pytest.raises(IoxError):
        c.match_intent("x", {})
    with pytest.raises(IoxError):
        client({"mode": "demo", "outcome": "match", "offers": []}).match_intent("x", {})
    with pytest.raises(IoxError):
        client({"mode": "demo", "outcome": "clarify", "offers": []}).match_intent("x", {})
