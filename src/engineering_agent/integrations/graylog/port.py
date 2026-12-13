"""Log search port."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from engineering_agent.domain.observability import LogEvent, LogPattern


class LogSource(Protocol):
    def search(
        self,
        *,
        query: str,
        start: datetime,
        end: datetime,
        service: str | None = None,
        allow_wide: bool = False,
        streams: tuple[str, ...] = (),
    ) -> list[LogEvent]: ...

    def patterns(
        self,
        *,
        query: str,
        start: datetime,
        end: datetime,
        allow_wide: bool = False,
        streams: tuple[str, ...] = (),
    ) -> list[LogPattern]: ...
