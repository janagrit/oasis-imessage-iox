"""Thin Oasis REST API v1 client with org caching, 5xx/timeout retries, and 4xx fast-fail."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

import httpx

from oasis_imessage.config import DEFAULT_OASIS_BASE_URL
from oasis_imessage.redaction import redact_payload, redact_text

logger = logging.getLogger(__name__)


class OasisError(Exception):
    """Base error for Oasis client failures."""


class OasisConfigError(OasisError):
    """Raised when required Oasis configuration (such as OASIS_API_KEY) is missing."""


class OasisAuthError(OasisError):
    """Raised on 401/403 authentication or authorization failures (never retried)."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


class OasisNotFoundError(OasisError):
    """Raised on 404 when a resource does not exist in this workspace."""


class OasisValidationError(OasisError):
    """Raised on 422 validation errors with field details."""

    def __init__(self, message: str, details: Any = None) -> None:
        super().__init__(message)
        self.details = details


class OasisAPIError(OasisError):
    """Raised on unexpected HTTP status codes or exhausted transport/5xx retries."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def _extract_list(payload: Any, candidate_keys: tuple[str, ...]) -> list[dict[str, Any]]:
    """Normalize Oasis list responses whether returned as a bare list or wrapped in an envelope."""
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in candidate_keys:
            val = payload.get(key)
            if isinstance(val, list):
                return [item for item in val if isinstance(item, dict)]
        data = payload.get("data")
        if isinstance(data, dict):
            for key in candidate_keys:
                val = data.get(key)
                if isinstance(val, list):
                    return [item for item in val if isinstance(item, dict)]
    return []


class OasisClient:
    """Thin wrapper around https://api.joinoasis.com/api/v1.

    - Authenticates with `X-API-Key` header.
    - Caches `org_id` from `GET /me/organization`.
    - Retries on 5xx responses and network timeouts (max 3 retries with exponential backoff).
    - Never retries 4xx responses; fails fast with clear errors on 401/403/404/422.
    """

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = DEFAULT_OASIS_BASE_URL,
        timeout: float = 10.0,
        max_retries: int = 3,
        backoff_base: float = 0.5,
        message_field: str = "content",
        transport: httpx.BaseTransport | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        cleaned_key = api_key.strip()
        if not cleaned_key:
            raise OasisConfigError(
                "OASIS_API_KEY is missing or empty. Set a dedicated key in .env (Settings -> API)."
            )

        self._api_key = cleaned_key
        self._base_url = base_url.rstrip("/")
        self._max_retries = max_retries
        self._backoff_base = backoff_base
        self._message_field = message_field
        self._sleep_fn = sleep_fn
        self._org_id: str | None = None
        self._org_data: dict[str, Any] | None = None

        self._client = httpx.Client(
            base_url=self._base_url,
            headers={
                "X-API-Key": self._api_key,
                "Accept": "application/json",
            },
            timeout=timeout,
            transport=transport,
        )

    def __repr__(self) -> str:
        return f"OasisClient(base_url={self._base_url!r}, org_id={self._org_id!r}, api_key='***')"

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> OasisClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @property
    def cached_org_id(self) -> str | None:
        return self._org_id

    def _safe_error_summary(self, response: httpx.Response) -> tuple[str, Any]:
        details: Any = None
        try:
            parsed = response.json()
            details = redact_payload(parsed, secrets=(self._api_key,))
            summary = str(details)
        except Exception:
            summary = redact_text(response.text[:300], secrets=(self._api_key,))
        return summary, details

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> Any:
        """Send an HTTP request with retry on 5xx/timeouts and immediate failure on 4xx."""
        rel_path = path if path.startswith("/") else f"/{path}"

        for attempt in range(self._max_retries + 1):
            try:
                response = self._client.request(
                    method=method.upper(),
                    url=rel_path,
                    params=params,
                    json=json_body,
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                safe_exc = redact_text(str(exc), secrets=(self._api_key,))
                if attempt < self._max_retries:
                    delay = self._backoff_base * (2**attempt)
                    logger.warning(
                        "Oasis transport error on %s %s (attempt %d/%d): %s; retrying in %.2fs",
                        method.upper(),
                        rel_path,
                        attempt + 1,
                        self._max_retries + 1,
                        safe_exc,
                        delay,
                    )
                    self._sleep_fn(delay)
                    continue
                raise OasisAPIError(
                    f"Transport/timeout error calling {method.upper()} {rel_path} "
                    f"after {self._max_retries + 1} attempts: {safe_exc}"
                ) from exc

            status = response.status_code

            if 200 <= status < 300:
                if status == 204 or not response.content:
                    return {}
                return response.json()

            if status in (401, 403):
                summary, _ = self._safe_error_summary(response)
                reason = (
                    "Unauthorized (bad or revoked OASIS_API_KEY)"
                    if status == 401
                    else "Forbidden (insufficient permissions for workspace)"
                )
                raise OasisAuthError(
                    status,
                    f"{reason} on {method.upper()} {rel_path}: {summary}",
                )

            if status == 404:
                summary, _ = self._safe_error_summary(response)
                raise OasisNotFoundError(
                    f"Resource not found in workspace on {method.upper()} {rel_path}: {summary}"
                )

            if status == 422:
                summary, details = self._safe_error_summary(response)
                raise OasisValidationError(
                    f"Validation failed (422) on {method.upper()} {rel_path}: {summary}",
                    details=details,
                )

            if 400 <= status < 500:
                summary, _ = self._safe_error_summary(response)
                raise OasisAPIError(
                    f"Client error ({status}) on {method.upper()} {rel_path}: {summary}",
                    status_code=status,
                )

            if status >= 500:
                summary, _ = self._safe_error_summary(response)
                if attempt < self._max_retries:
                    delay = self._backoff_base * (2**attempt)
                    logger.warning(
                        "Oasis server error %d on %s %s (attempt %d/%d); retrying in %.2fs",
                        status,
                        method.upper(),
                        rel_path,
                        attempt + 1,
                        self._max_retries + 1,
                        delay,
                    )
                    self._sleep_fn(delay)
                    continue
                raise OasisAPIError(
                    f"Server error ({status}) on {method.upper()} {rel_path} "
                    f"after {self._max_retries + 1} attempts: {summary}",
                    status_code=status,
                )

        raise OasisAPIError(f"Unexpected exit in request loop for {method} {rel_path}")

    def get_organization(self, *, force_refresh: bool = False) -> dict[str, Any]:
        """Fetch `/me/organization` and cache `org_id`."""
        if self._org_data is not None and self._org_id and not force_refresh:
            return self._org_data

        data = self.request("GET", "/me/organization")
        if not isinstance(data, dict):
            raise OasisAPIError("Unexpected non-object response from GET /me/organization")

        org_id = (
            data.get("org_id")
            or data.get("id")
            or (data.get("organization") or {}).get("id")
            or (data.get("organization") or {}).get("org_id")
            or (data.get("data") or {}).get("org_id")
            or (data.get("data") or {}).get("id")
        )
        if not org_id or not isinstance(org_id, str):
            raise OasisAPIError(
                f"Could not locate org_id in GET /me/organization response keys: {sorted(data.keys())}"
            )

        self._org_id = org_id
        self._org_data = data
        return data

    def ensure_org_id(self) -> str:
        """Return cached `org_id`, fetching `/me/organization` on first call."""
        if not self._org_id:
            self.get_organization()
        assert self._org_id is not None
        return self._org_id

    def list_agents(self) -> list[dict[str, Any]]:
        org_id = self.ensure_org_id()
        payload = self.request("GET", f"/organizations/{org_id}/agents")
        return _extract_list(payload, ("agents", "items", "results", "data"))

    def get_agent(self, agent_id: str) -> dict[str, Any]:
        payload = self.request("GET", f"/agents/{agent_id}")
        return payload if isinstance(payload, dict) else {"data": payload}

    def list_rooms(self) -> list[dict[str, Any]]:
        org_id = self.ensure_org_id()
        payload = self.request("GET", f"/organizations/{org_id}/rooms")
        return _extract_list(payload, ("rooms", "items", "results", "data"))

    def list_messages(
        self,
        room_id: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        payload = self.request("GET", f"/rooms/{room_id}/messages", params=params)
        return _extract_list(payload, ("messages", "items", "results", "data"))

    def post_message(
        self,
        room_id: str,
        text: str,
        *,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Post a message to the exact room/thread `room_id` came from."""
        if not room_id:
            raise ValueError("room_id is required when posting a reply")
        body: dict[str, Any] = {self._message_field: text}
        if extra:
            body.update(extra)
        payload = self.request("POST", f"/rooms/{room_id}/messages", json_body=body)
        if isinstance(payload, dict):
            if isinstance(payload.get("message"), dict):
                return payload["message"]
            if isinstance(payload.get("data"), dict):
                return payload["data"]
            return payload
        return {"raw": payload}

    def list_schedules(self) -> list[dict[str, Any]]:
        org_id = self.ensure_org_id()
        payload = self.request("GET", f"/organizations/{org_id}/schedules")
        return _extract_list(payload, ("schedules", "workflows", "items", "results", "data"))

    def list_pending_approvals(self) -> list[dict[str, Any]]:
        org_id = self.ensure_org_id()
        payload = self.request("GET", f"/organizations/{org_id}/pending-approvals")
        return _extract_list(payload, ("approvals", "pending_approvals", "items", "results", "data"))
