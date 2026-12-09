"""Vendor HTTP rules shared by integration adapters."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx

from engineering_agent.core.errors import (
    IntegrationAuthError,
    IntegrationError,
    ModelUnavailable,
    NotFound,
    PolicyError,
    ProviderTimeout,
    RateLimited,
)
from engineering_agent.llm.retry import with_retries


def safe_status(response: httpx.Response) -> None:
    """Raise a domain error. The vendor body is not copied into the message."""
    code = response.status_code
    if code < 400:
        return
    request_id = response.headers.get("x-request-id", "")
    message = f"HTTP {code}"
    if request_id:
        message = f"{message} request_id={request_id}"
    if code == 429:
        retry_after = response.headers.get("retry-after")
        seconds = (
            float(retry_after)
            if retry_after and retry_after.replace(".", "", 1).isdigit()
            else None
        )
        raise RateLimited(message, retry_after_s=seconds)
    if code == 408:
        raise ProviderTimeout(message)
    if code in {401, 403}:
        raise IntegrationAuthError(message)
    if code == 404:
        raise NotFound(message)
    if code in {502, 503, 504}:
        raise ModelUnavailable(message)
    raise IntegrationError(message, status_code=code)


def send(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    json: dict[str, Any] | None = None,
    params: dict[str, str] | None = None,
    timeout: float,
    allow_post: bool = False,
    sleeper: Callable[[float], None] | None = None,
) -> httpx.Response:
    if "/api/admin" in url:
        raise PolicyError("admin endpoints are refused")
    if method not in {"GET", "POST"}:
        raise PolicyError(f"{method} is not allowed")
    if method == "POST" and not allow_post:
        raise PolicyError("POST is not allowed for this call")

    def attempt() -> httpx.Response:
        response = client.request(method, url, json=json, params=params, timeout=timeout)
        if response.status_code in {408, 429, 502, 503, 504}:
            safe_status(response)
        return response

    response = with_retries(attempt) if sleeper is None else with_retries(attempt, sleeper=sleeper)
    safe_status(response)
    return response
