"""Which Teams messages the agent may answer. The Graph client stays outside this module."""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from html import unescape
from typing import Any

AGENT_PREFIX = "Agent: "
PRIVATE_WAIT = timedelta(minutes=5)
PRIVATE_HORIZON = timedelta(hours=24)
CHANNEL_HORIZON = timedelta(hours=2)


def plain_text(message: dict[str, Any]) -> str:
    body = _mapping(message.get("body"))
    content = str(body.get("content") or "")
    if str(body.get("contentType") or "").lower() == "html":
        content = re.sub(r"<[^>]+>", " ", content)
        content = unescape(content)
    return re.sub(r"\s+", " ", content).strip()


def sender_id(message: dict[str, Any]) -> str:
    user = _mapping(_mapping(message.get("from")).get("user"))
    return str(user.get("id") or "")


def created_at(message: dict[str, Any]) -> datetime | None:
    raw = str(message.get("createdDateTime") or "")
    if not raw:
        return None
    return datetime.fromisoformat(raw.replace("Z", "+00:00"))


def is_agent_text(text: str) -> bool:
    return text.startswith(AGENT_PREFIX)


def is_question(text: str) -> bool:
    if "?" in text:
        return True
    return len(text.split()) >= 8


def private_unanswered(
    messages: list[dict[str, Any]], me_id: str, now: datetime
) -> dict[str, Any] | None:
    """The latest inbound private message, once the operator has left it for five minutes."""
    ordered = sorted(
        (item for item in messages if _human(item)),
        key=lambda item: item.get("createdDateTime") or "",
    )
    if not ordered:
        return None
    last = ordered[-1]
    if sender_id(last) == me_id or is_agent_text(plain_text(last)):
        return None
    created = created_at(last)
    if created is None:
        return None
    age = now - created
    if age < PRIVATE_WAIT or age > PRIVATE_HORIZON:
        return None
    return last


def channel_questions(
    messages: list[dict[str, Any]],
    me_id: str,
    seen: set[str],
    now: datetime,
) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for message in messages:
        message_id = str(message.get("id") or "")
        if not message_id or message_id in seen or not _human(message):
            continue
        if sender_id(message) == me_id:
            continue
        text = plain_text(message)
        created = created_at(message)
        if created is None or now - created > CHANNEL_HORIZON:
            continue
        if is_agent_text(text) or not is_question(text):
            continue
        found.append(message)
    return found


def _human(message: dict[str, Any]) -> bool:
    if str(message.get("messageType") or "message") != "message":
        return False
    return bool(sender_id(message))


def _mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    return {}
