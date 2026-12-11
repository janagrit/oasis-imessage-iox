from __future__ import annotations

import httpx
import pytest

from oasis_imessage.oasis_client import (
    OasisAPIError,
    OasisAuthError,
    OasisClient,
    OasisConfigError,
    OasisNotFoundError,
    OasisValidationError,
)


def test_missing_api_key_fails_fast() -> None:
    with pytest.raises(OasisConfigError, match="OASIS_API_KEY is missing"):
        OasisClient("   ")


def test_org_id_cached_and_auth_header_sent() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert request.headers["X-API-Key"] == "test-secret-key"
        return httpx.Response(200, json={"org_id": "org_abc123", "name": "Demo Org"})

    transport = httpx.MockTransport(handler)
    with OasisClient("test-secret-key", transport=transport) as client:
        assert client.ensure_org_id() == "org_abc123"
        assert client.ensure_org_id() == "org_abc123"
        assert calls == 1
        assert "test-secret-key" not in repr(client)


def test_401_fails_immediately_without_retry() -> None:
    """Acceptance Test #12: Revoked/wrong Oasis key fails fast, never retries 4xx."""
    attempts = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(401, json={"error": "revoked key test-secret-key"})

    transport = httpx.MockTransport(handler)
    with OasisClient(
        "test-secret-key",
        transport=transport,
        sleep_fn=sleeps.append,
    ) as client:
        with pytest.raises(OasisAuthError) as exc_info:
            client.get_organization()

    assert attempts == 1
    assert sleeps == []
    assert exc_info.value.status_code == 401
    assert "test-secret-key" not in str(exc_info.value)


def test_404_and_422_never_retried() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if request.url.path.endswith("/missing"):
            return httpx.Response(404, json={"detail": "not found"})
        return httpx.Response(422, json={"fields": ["content"]})

    transport = httpx.MockTransport(handler)
    with OasisClient("test-secret-key", transport=transport, sleep_fn=lambda _: None) as client:
        with pytest.raises(OasisNotFoundError):
            client.request("GET", "/rooms/missing")
        assert attempts == 1

        with pytest.raises(OasisValidationError) as val_err:
            client.request("POST", "/rooms/r1/messages", json_body={})
        assert attempts == 2
        assert val_err.value.details == {"fields": ["content"]}


def test_retries_5xx_and_timeouts_up_to_max_retries() -> None:
    attempts = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ReadTimeout("timed out")
        if attempts in (2, 3):
            return httpx.Response(503, json={"error": "temporarily unavailable"})
        return httpx.Response(200, json={"id": "org_recovered"})

    transport = httpx.MockTransport(handler)
    with OasisClient(
        "test-secret-key",
        transport=transport,
        max_retries=3,
        backoff_base=0.25,
        sleep_fn=sleeps.append,
    ) as client:
        assert client.ensure_org_id() == "org_recovered"

    assert attempts == 4
    assert sleeps == [0.25, 0.5, 1.0]


def test_exhausted_5xx_raises_oasis_api_error() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(502, text="Bad Gateway")

    transport = httpx.MockTransport(handler)
    with OasisClient(
        "test-secret-key",
        transport=transport,
        max_retries=3,
        sleep_fn=lambda _: None,
    ) as client:
        with pytest.raises(OasisAPIError) as exc_info:
            client.get_organization()

    assert attempts == 4
    assert exc_info.value.status_code == 502
