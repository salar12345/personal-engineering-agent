"""In-memory conversations for the local browser page."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from threading import Lock
from uuid import uuid4

from engineering_agent.application.chat import ChatSession, ChatTurn
from engineering_agent.core.errors import InvalidRequest

OpenSession = Callable[[str], tuple[ChatSession, list[str]]]


@dataclass
class _Slot:
    session: ChatSession
    notices: list[str]
    lock: Lock = field(default_factory=Lock)
    announced: bool = False


class BrowserChat:
    def __init__(self, open_session: OpenSession) -> None:
        self._open = open_session
        self._slots: dict[str, _Slot] = {}
        self._guard = Lock()

    def send(self, session_id: str | None, message: str, role: str) -> dict[str, object]:
        text = message.strip()
        if not text:
            raise InvalidRequest("message is empty")
        slot_id, slot = self._slot(session_id, role)
        with slot.lock:
            turn = slot.session.respond(text)
            return self._payload(slot_id, slot, turn)

    def decide(self, session_id: str, approved: bool) -> dict[str, object]:
        slot = self._existing(session_id)
        with slot.lock:
            turn = slot.session.decide(approved)
            return self._payload(session_id, slot, turn)

    def _slot(self, session_id: str | None, role: str) -> tuple[str, _Slot]:
        with self._guard:
            if session_id and session_id in self._slots:
                return session_id, self._slots[session_id]
            session, notices = self._open(role)
            slot_id = uuid4().hex
            slot = _Slot(session=session, notices=list(notices))
            self._slots[slot_id] = slot
            return slot_id, slot

    def _existing(self, session_id: str) -> _Slot:
        with self._guard:
            slot = self._slots.get(session_id)
        if slot is None:
            raise InvalidRequest("chat session not found")
        return slot

    @staticmethod
    def _payload(session_id: str, slot: _Slot, turn: ChatTurn) -> dict[str, object]:
        notices: list[str] = []
        if not slot.announced:
            notices = list(slot.notices)
            slot.announced = True
        approval: dict[str, object] | None = None
        if turn.approval is not None:
            approval = {
                "tool": turn.approval.tool,
                "arguments": _json_ready(turn.approval.arguments),
            }
        return {
            "session_id": session_id,
            "reply": turn.text,
            "notices": notices,
            "approval": approval,
        }


def _json_ready(value: dict[str, object]) -> dict[str, object]:
    loaded = json.loads(json.dumps(value, default=str))
    if isinstance(loaded, dict):
        return {str(key): item for key, item in loaded.items()}
    return {}
