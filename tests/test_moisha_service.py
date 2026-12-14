"""Unit tests for Moisha US validation, strict comparable matching, and price-change tracking."""

from __future__ import annotations

from pathlib import Path

import httpx

from oasis_imessage.moisha_server import sync_moisha_agent
from oasis_imessage.moisha_service import (
    MoishaService,
    US_ONLY_ERROR_MESSAGE,
    check_offline_us_address_heuristic,
    compute_market_overview,
    create_prototype_monitoring_state,
    evaluate_competitor_match,
    parse_airbnb_listing_url,
    parse_pasted_airbnb_search_text,
    partition_competitors,
)
from oasis_imessage.oasis_client import OasisClient


def test_us_location_validation_accepts_us_and_rejects_non_us(tmp_path: Path) -> None:
    svc = MoishaService(tmp_path / "moisha.json", allow_network=False)

    ok_zip, _ = svc.register_property(
        airbnb_url="https://www.airbnb.com/rooms/31249608",
        address_or_zip="78704",
        bedrooms=3,
        nightly_price=285,
    )
    assert ok_zip is True
    st = svc.load_state()
    assert st.property is not None
    assert st.property.zipCode == "78704"
    assert st.property.airbnbRoomId == "31249608"

    for non_us in ("Toronto, ON M5V 2T6", "London, UK SW1A 1AA", "Cancun, Mexico", "Paris, France"):
        ok, err = svc.register_property(
            airbnb_url="https://www.airbnb.com/rooms/99999999",
            address_or_zip=non_us,
            bedrooms=2,
            nightly_price=200,
        )
        assert ok is False
        assert err == US_ONLY_ERROR_MESSAGE

    assert check_offline_us_address_heuristic("Austin, tx")["state"] == "TX"
    assert parse_airbnb_listing_url("airbnb.com/rooms/12345678?guests=4") == (
        "https://www.airbnb.com/rooms/12345678",
        "12345678",
    )
    assert parse_airbnb_listing_url("https://example.com/rooms/12345") is None


def test_strict_comparable_matching_excludes_studios_and_rooms() -> None:
    proto = create_prototype_monitoring_state()
    assert proto.property is not None
    parts = partition_competitors(proto.property, proto.competitors)

    # 5 exact 3BR entire-home primary comps, 1 2BR secondary, 1 studio excluded
    assert len(parts["primary"]) == 5
    assert len(parts["secondary"]) == 1
    assert parts["secondary"][0].listing.bedrooms == 2
    assert len(parts["excluded"]) == 1
    assert parts["excluded"][0].listing.propertyType == "studio"

    # Private room with 3 bedrooms must still be excluded from an entire-home benchmark
    private_room = parts["primary"][0].listing.model_copy(update={"propertyType": "private_room"})
    ev = evaluate_competitor_match(proto.property, private_room)
    assert ev.tier == "excluded"


def test_market_overview_action_states_and_price_updates(tmp_path: Path) -> None:
    svc = MoishaService(tmp_path / "moisha.json", allow_network=False)
    state = svc.seed_demo_state()
    assert state.property is not None

    parts = partition_competitors(state.property, state.competitors)
    # Prototype primary prices: 183, 206, 229, 243, 247 -> avg = 222
    overview = compute_market_overview(
        state.property,
        parts["primary"],
        state.priceChanges,
        state.previousCheckAt,
        state.lastCheckChangesCount,
    )
    assert overview.competitorAveragePrice == 222
    # 245 vs 222 is +10.4% -> aligned (threshold is ±12%)
    assert overview.actionState == "aligned"

    ok_high, rep_high = svc.update_my_price(275)
    assert ok_high is True and "needs_attention" in rep_high

    ok_low, rep_low = svc.update_my_price(185)
    assert ok_low is True and "opportunity" in rep_low


def test_pasted_airbnb_search_import_and_price_change_recording(tmp_path: Path) -> None:
    svc = MoishaService(tmp_path / "moisha.json", allow_network=False)
    svc.register_property(
        address_or_zip="1114 Florida Ave NE, Washington, DC 20002",
        bedrooms=3,
        nightly_price=230,
    )

    pasted = """
    Home in Washington
    Sunny Capitol Hill 3BR Rowhome
    3 bedrooms · 3 beds · 2.5 baths
    $240 for 1 night
    Studio in Washington
    Cozy Basement Studio
    Studio · 1 bath
    $125 per night
    """
    parsed = parse_pasted_airbnb_search_text(pasted)
    assert len(parsed) == 2

    ok, msg = svc.add_competitor(pasted_search_text=pasted)
    assert ok is True
    assert "Sunny Capitol Hill 3BR Rowhome ($240/nt, 3BR) -> primary" in msg
    assert "Cozy Basement Studio ($125/nt, 0BR) -> excluded" in msg

    # Now observe a price drop on Sunny Capitol Hill 3BR Rowhome
    ok_chk, chk_msg = svc.check_prices(observed_prices={"Sunny Capitol Hill": 205})
    assert ok_chk is True
    assert "$240 -> $205/night (-14.6%)" in chk_msg

    feed = svc.format_price_changes_report()
    assert "Sunny Capitol Hill 3BR Rowhome (3BR): $240 -> $205/night (-14.6%)" in feed


def test_sync_moisha_agent_creates_and_updates_in_oasis(tmp_path: Path) -> None:
    agents_db: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == "/api/v1/me/organization":
            return httpx.Response(200, json={"org_id": "org_1"})
        if req.method == "GET" and req.url.path == "/api/v1/organizations/org_1/agents":
            return httpx.Response(200, json={"agents": agents_db})
        if req.method == "POST" and req.url.path == "/api/v1/organizations/org_1/agents":
            import json

            body = json.loads(req.content.decode())
            created = {"agent_id": "agt_moisha_1", **body}
            agents_db.append(created)
            return httpx.Response(201, json=created)
        if req.method == "PUT" and req.url.path == "/api/v1/agents/agt_moisha_1":
            import json

            body = json.loads(req.content.decode())
            agents_db[0].update(body)
            return httpx.Response(200, json=agents_db[0])
        return httpx.Response(404)

    env_file = tmp_path / ".env"
    env_file.write_text("OASIS_API_KEY=test\n")

    with OasisClient("test", transport=httpx.MockTransport(handler)) as client:
        first = sync_moisha_agent(client, env_path=env_file)
        assert first["action"] == "created"
        assert first["agent_id"] == "agt_moisha_1"
        assert "OASIS_AGENT_ID=agt_moisha_1" in env_file.read_text()

        second = sync_moisha_agent(client, env_path=env_file)
        assert second["action"] == "updated"
        assert second["agent_id"] == "agt_moisha_1"
