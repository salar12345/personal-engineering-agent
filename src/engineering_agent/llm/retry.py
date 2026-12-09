"""Shared retry policy for provider calls."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import TypeVar

from engineering_agent.core.errors import (
    ContextOverflow,
    InvalidRequest,
    ModelUnavailable,
    ProviderTimeout,
    RateLimited,
)

T = TypeVar("T")

RETRYABLE = (RateLimited, ProviderTimeout, ModelUnavailable)


def with_retries(
    call: Callable[[], T], *, attempts: int = 3, sleeper: Callable[[float], None] = time.sleep
) -> T:
    """Retry timeouts, 429s, and 502/503/504. Other provider errors propagate immediately."""
    delay = 0.2
    last: Exception | None = None
    for attempt in range(attempts):
        try:
            return call()
        except RETRYABLE as exc:
            last = exc
            if attempt == attempts - 1:
                raise
            retry_after = delay
            if isinstance(exc, RateLimited) and exc.retry_after_s is not None:
                retry_after = exc.retry_after_s
            sleeper(min(retry_after, 30.0))
            delay = min(delay * 2, 30.0)
        except (InvalidRequest, ContextOverflow):
            raise
    if last is not None:
        raise last
    raise ModelUnavailable("provider call failed")
