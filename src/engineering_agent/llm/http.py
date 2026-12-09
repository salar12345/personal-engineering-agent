"""Map provider HTTP statuses onto domain errors. Response bodies are not included."""

from __future__ import annotations

import httpx

from engineering_agent.core.errors import (
    ContextOverflow,
    IntegrationAuthError,
    InvalidRequest,
    ModelUnavailable,
    ProviderTimeout,
    RateLimited,
)


def raise_for_status(response: httpx.Response) -> None:
    code = response.status_code
    if code < 400:
        return
    request_id = response.headers.get("x-request-id", "")
    message = f"HTTP {code}"
    if request_id:
        message = f"{message} request_id={request_id}"
    if code == 429:
        retry_after = response.headers.get("retry-after")
        seconds = float(retry_after) if retry_after and retry_after.isdigit() else None
        raise RateLimited(message, retry_after_s=seconds)
    if code in {408}:
        raise ProviderTimeout(message)
    if code in {401, 403}:
        raise IntegrationAuthError(message)
    if code in {502, 503, 504}:
        raise ModelUnavailable(message)
    body_hint = ""
    try:
        body_hint = response.text.lower()
    except Exception:
        body_hint = ""
    if code == 400 and ("context" in body_hint or "maximum" in body_hint and "token" in body_hint):
        raise ContextOverflow(message)
    raise InvalidRequest(message)
