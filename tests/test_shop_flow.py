"""Acceptance tests from the IOX iMessage brief, run against the REHEARSAL mock IOX."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from oasis_imessage.config import Settings
from oasis_imessage.iox_client import HttpIoxClient, IoxError, MockIoxClient
from oasis_imessage.shop_flow import REHEARSAL_PREFIX, SessionStore, ShopFlow
from oasis_imessage.webhook_server import create_app

ASK = "I'm looking for a print I can pick up here today."


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


def make_flow(tmp_path: Path, iox: MockIoxClient | None = None, clock: Clock | None = None) -> tuple[ShopFlow, MockIoxClient]:
    iox = iox or MockIoxClient()
    flow = ShopFlow(iox, SessionStore(tmp_path / "s.json"), id_salt="test-salt", clock=clock or Clock(), phase="full")
    return flow, iox


def test_match_renders_only_iox_fields_and_labels_rehearsal(tmp_path: Path) -> None:
    flow, iox = make_flow(tmp_path)
    reply = flow.handle(ASK, thread_id="t1", delivery_id="d1")
    assert reply.startswith(REHEARSAL_PREFIX)
    for value in ("Rehearsal Print Studio", "Limited risograph print", "Free", "today 5:00 PM", "Booth 12 (rehearsal)"):
        assert value in reply
    assert "Reply CLAIM" in reply
    assert iox.claim_calls == 0


def test_no_match_never_invents_an_offer(tmp_path: Path) -> None:
    flow, _ = make_flow(tmp_path)
    reply = flow.handle("where is the nearest pharmacy", thread_id="t1")
    assert "couldn't find a live offer" in reply
    assert "CLAIM" not in reply
    assert "Rehearsal Print Studio" not in reply


def test_vague_request_gets_one_clarifying_question_and_no_offer(tmp_path: Path) -> None:
    flow, _ = make_flow(tmp_path)
    reply = flow.handle("something cool", thread_id="t1")
    assert reply.count("?") == 1 and "CLAIM" not in reply


def test_claim_creates_exactly_one_claim_even_when_double_sent(tmp_path: Path) -> None:
    flow, iox = make_flow(tmp_path)
    flow.handle(ASK, thread_id="t1", delivery_id="d1")
    first = flow.handle("CLAIM", thread_id="t1", delivery_id="d2")
    second = flow.handle("claim", thread_id="t1", delivery_id="d3")  # shopper double-sends
    retried = flow.handle("CLAIM", thread_id="t1", delivery_id="d2")  # Oasis retries the same delivery

    assert len(iox.claims) == 1 and iox.inventory == 4
    assert "claim is confirmed" in first and "Add to Apple Wallet: https://example.invalid/rehearsal-pass" in first
    assert "already claimed" in second
    assert retried == first


def test_claim_without_shown_offer_does_nothing(tmp_path: Path) -> None:
    flow, iox = make_flow(tmp_path)
    assert "no active offer" in flow.handle("CLAIM", thread_id="t1")
    assert iox.claim_calls == 0


def test_claim_is_scoped_to_the_thread_that_saw_the_offer(tmp_path: Path) -> None:
    flow, iox = make_flow(tmp_path)
    flow.handle(ASK, thread_id="shopper-a")
    assert "no active offer" in flow.handle("CLAIM", thread_id="shopper-b")
    assert iox.claim_calls == 0


@pytest.mark.parametrize("state,phrase", [("expired", "expired"), ("sold_out", "sold out"), ("closed", "closed")])
def test_states_reply_current_state_and_create_no_claim(tmp_path: Path, state: str, phrase: str) -> None:
    flow, iox = make_flow(tmp_path)
    flow.handle(ASK, thread_id="t1")
    iox.offer["state"] = state  # offer changes after it was shown
    reply = flow.handle("CLAIM", thread_id="t1")
    assert phrase in reply and "no claim was made" in reply
    assert iox.claims == {}
    # The dead offer is forgotten: another CLAIM does not hit IOX again.
    calls = iox.claim_calls
    assert "no active offer" in flow.handle("CLAIM", thread_id="t1")
    assert iox.claim_calls == calls


def test_sold_out_by_inventory(tmp_path: Path) -> None:
    flow, iox = make_flow(tmp_path, MockIoxClient(inventory=0))
    flow.handle(ASK, thread_id="t1")
    assert "sold out" in flow.handle("CLAIM", thread_id="t1")
    assert iox.claims == {}


def test_offer_shown_as_not_live_is_not_claimable(tmp_path: Path) -> None:
    iox = MockIoxClient()
    iox.offer["state"] = "closed"
    flow, _ = make_flow(tmp_path, iox)
    assert "closed" in flow.handle(ASK, thread_id="t1")
    assert "no active offer" in flow.handle("CLAIM", thread_id="t1")


def test_new_offer_version_makes_old_claim_stale(tmp_path: Path) -> None:
    flow, iox = make_flow(tmp_path)
    flow.handle(ASK, thread_id="t1")
    iox.offer["version"] = "v2"
    assert "changed since I showed it" in flow.handle("CLAIM", thread_id="t1")
    assert iox.claims == {}


def test_offer_list_expires_after_ttl(tmp_path: Path) -> None:
    clock = Clock()
    flow, iox = make_flow(tmp_path, clock=clock)
    flow.handle(ASK, thread_id="t1")
    clock.now += 3600
    assert "expired" in flow.handle("CLAIM", thread_id="t1")
    assert iox.claim_calls == 0


def test_pass_link_arrives_later_via_pass(tmp_path: Path) -> None:
    flow, iox = make_flow(tmp_path, MockIoxClient(pass_install_url=None))
    flow.handle(ASK, thread_id="t1")
    assert "Reply PASS" in flow.handle("CLAIM", thread_id="t1")
    iox.claims[next(iter(iox.claims))]["pass_install_url"] = "https://example.invalid/pass-2"
    reply = flow.handle("PASS", thread_id="t1")
    assert "https://example.invalid/pass-2" in reply and len(iox.claims) == 1


def test_sessions_survive_restart_without_storing_raw_text(tmp_path: Path) -> None:
    flow, iox = make_flow(tmp_path)
    flow.handle(ASK, thread_id="+14155550123", delivery_id="d1")
    stored = (tmp_path / "s.json").read_text()
    assert "pick up here today" not in stored and "4155550123" not in stored and '"d1"' not in stored

    flow2 = ShopFlow(iox, SessionStore(tmp_path / "s.json"), id_salt="test-salt", clock=Clock(), phase="full")
    assert "claim is confirmed" in flow2.handle("CLAIM", thread_id="+14155550123")


def test_iox_down_gives_safe_error(tmp_path: Path) -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    iox = HttpIoxClient("https://iox.invalid", "k", transport=httpx.MockTransport(boom))
    flow = ShopFlow(iox, SessionStore(tmp_path / "s.json"), id_salt="x", phase="full")
    reply = flow.handle(ASK, thread_id="t1")
    assert "can't reach the offers system" in reply and "iox.invalid" not in reply


def test_incomplete_iox_offer_is_rejected_not_guessed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "match", "offer": {"offer_id": "o1", "version": "v1"}})

    iox = HttpIoxClient("https://iox.invalid", "k", transport=httpx.MockTransport(handler))
    with pytest.raises(IoxError):
        iox.match_intent(ASK, {})


def test_http_client_sends_idempotency_key_and_bearer() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers["authorization"]
        seen["idem"] = request.headers["idempotency-key"]
        return httpx.Response(200, json={"status": "claimed", "claim_id": "c1", "pass_install_url": "https://w.invalid/p"})

    iox = HttpIoxClient("https://iox.invalid", "svc-key", transport=httpx.MockTransport(handler))
    result = iox.claim_offer("o1", "v1", "idem-123")
    assert result.claim_id == "c1" and seen == {"auth": "Bearer svc-key", "idem": "idem-123"}


def _client(tmp_path: Path, secret: str | None = "s3cret") -> tuple[TestClient, MockIoxClient]:
    flow, iox = make_flow(tmp_path)
    settings = Settings(oasis_api_key="k", webhook_secret=secret, state_path=tmp_path / "st.json")
    return TestClient(create_app(None, settings, shop=flow)), iox


def test_tool_endpoint_round_trip_and_auth(tmp_path: Path) -> None:
    client, iox = _client(tmp_path)
    body = {"text": ASK, "thread_id": "t1", "message_id": "m1"}
    assert client.post("/tools/shop", json=body).status_code == 401
    r = client.post("/tools/shop", json=body, headers={"X-Webhook-Secret": "s3cret"})
    assert r.status_code == 200 and "Reply CLAIM" in r.json()["reply"]
    r = client.post("/tools/shop", json={"text": "CLAIM", "thread_id": "t1", "message_id": "m2"}, headers={"X-Webhook-Secret": "s3cret"})
    assert "claim is confirmed" in r.json()["reply"] and len(iox.claims) == 1


def test_get_or_link_preview_can_never_claim(tmp_path: Path) -> None:
    client, iox = _client(tmp_path)
    client.post("/tools/shop", json={"text": ASK, "thread_id": "t1"}, headers={"X-Webhook-Secret": "s3cret"})
    assert client.get("/tools/shop", params={"text": "CLAIM", "thread_id": "t1"}).status_code == 405
    assert iox.claim_calls == 0


def test_tool_refuses_to_run_without_secret(tmp_path: Path) -> None:
    client, _ = _client(tmp_path, secret=None)
    assert client.post("/tools/shop", json={"text": ASK, "thread_id": "t1"}).status_code == 503


def test_walletwallet_key_is_refused(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("WALLETWALLET_API_KEY", "nope")
    with pytest.raises(ValueError, match="WALLETWALLET"):
        Settings.from_env(env_file=tmp_path / "missing.env")


# ---- IOX milestone 1: discovery only (default phase) -------------------------------------

def _live_discovery(tmp_path: Path, body: dict) -> tuple[ShopFlow, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=body)

    iox = HttpIoxClient("https://iox.invalid", "read-only", transport=httpx.MockTransport(handler))
    return ShopFlow(iox, SessionStore(tmp_path / "s.json"), id_salt="x"), seen


LIVE_OFFER = {
    "offer_id": "o1", "version": "v3", "merchant_name": "Dashboard Merchant", "item_title": "Test print",
    "price_display": "Free", "claim_cutoff": "6 PM", "pickup_location": "Table 4", "state": "live",
}


def test_discovery_match_is_labeled_and_offers_no_claim(tmp_path: Path) -> None:
    flow, seen = _live_discovery(tmp_path, {"status": "match", "offer": LIVE_OFFER})
    reply = flow.handle(ASK, thread_id="t1")
    assert reply.startswith("(IOX demo) ")
    assert "Dashboard Merchant: Test print" in reply and "Table 4" in reply
    assert "CLAIM" not in reply
    assert [r.method for r in seen] == ["POST"] and seen[0].url.path == "/match-intent"  # no getOffer read-back


def test_discovery_no_match(tmp_path: Path) -> None:
    flow, _ = _live_discovery(tmp_path, {"status": "no_match"})
    assert flow.handle("coffee?", thread_id="t1") == "(IOX demo) I couldn't find a live offer for that right now."


def test_discovery_never_claims_or_issues_wallet(tmp_path: Path) -> None:
    flow, seen = _live_discovery(tmp_path, {"status": "match", "offer": LIVE_OFFER})
    flow.handle(ASK, thread_id="t1")
    for text in ("CLAIM", "claim", "PASS"):
        assert "Claiming isn't available yet" in flow.handle(text, thread_id="t1")
    assert len(seen) == 1  # only the one match call; nothing hit a claim route


def test_phone_numbers_are_scrubbed_before_reaching_iox(tmp_path: Path) -> None:
    import json

    flow, seen = _live_discovery(tmp_path, {"status": "no_match"})
    flow.handle("print please, text me at +19175550123 or 917 555 0123", thread_id="+19175550123")
    sent = seen[0].content.decode()
    assert "5550123" not in sent and "9175550123" not in sent
    assert json.loads(sent)["query"].startswith("print please")


def test_test_label_can_be_turned_off(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "no_match"})

    iox = HttpIoxClient("https://iox.invalid", "k", transport=httpx.MockTransport(handler))
    flow = ShopFlow(iox, SessionStore(tmp_path / "s.json"), id_salt="x", test_label=False)
    assert not flow.handle("x", thread_id="t").startswith("(")


def test_mock_discovery_rehearsal_has_no_claim_line(tmp_path: Path) -> None:
    flow = ShopFlow(MockIoxClient(), SessionStore(tmp_path / "s.json"), id_salt="x")
    reply = flow.handle(ASK, thread_id="t1")
    assert reply.startswith(REHEARSAL_PREFIX) and "CLAIM" not in reply
