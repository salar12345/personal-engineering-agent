"""Error tracker port."""

from __future__ import annotations

from typing import Protocol

from engineering_agent.domain.observability import ErrorEvent, ErrorIssue, ReleaseStat


class ErrorTracker(Protocol):
    def list_issues(self, project: str, query: str) -> list[ErrorIssue]: ...

    def get_latest_event(self, issue_id: str) -> ErrorEvent: ...

    def releases(self, project: str) -> list[ReleaseStat]: ...
