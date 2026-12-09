"""Redaction shared by logs, tool results, and stored reports."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

REDACTED = "[REDACTED]"

_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)(\S+)"),
    re.compile(r"(?i)(private-token\s*[:=]\s*)(\S+)"),
    re.compile(r"(?i)\b((?:xai-|sk-)[A-Za-z0-9_\-]{8,})\b"),
    re.compile(r"\b(AKIA[0-9A-Z]{16})"),
    re.compile(r"\b(eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,})\b"),
    re.compile(r"(?i)(password=)(\S+)"),
)


def redact_text(value: str) -> str:
    """Replace known secret shapes. Grouped patterns keep the label and hide the value."""
    redacted = value
    for pattern in _PATTERNS:
        if pattern.groups == 2:
            redacted = pattern.sub(rf"\1{REDACTED}", redacted)
        else:
            redacted = pattern.sub(REDACTED, redacted)
    return redacted


def redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        return {str(key): redact_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_value(item) for item in value)
    return value


def cap_text(value: str, max_bytes: int) -> str:
    encoded = value.encode("utf-8")
    if len(encoded) <= max_bytes:
        return value
    return encoded[:max_bytes].decode("utf-8", errors="ignore") + "\n[truncated]"
