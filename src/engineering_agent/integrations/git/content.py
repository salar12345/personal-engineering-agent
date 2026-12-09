"""Shared limits for reading one repository file."""

from __future__ import annotations

import base64

from engineering_agent.core.errors import PolicyError
from engineering_agent.core.redaction import cap_text, redact_text

MAX_FILE_CHARS = 8_000
_BLOCKED = ("/.env", ".pem", "id_rsa", "credentials", "secret")


def refuse_secret_path(path: str) -> None:
    lowered = path.lower()
    if any(piece in lowered for piece in _BLOCKED):
        raise PolicyError("that file is not readable")


def decode_file(content: str, encoding: str) -> str:
    raw = content.encode("utf-8")
    if encoding == "base64":
        raw = base64.b64decode(content)
    text = raw.decode("utf-8", errors="replace")
    return cap_text(redact_text(text), MAX_FILE_CHARS)
