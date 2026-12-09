"""Read-only Jira port. The model cannot choose another site or project."""

from __future__ import annotations

from typing import Protocol

from engineering_agent.domain.jira import JiraIssue


class IssueTracker(Protocol):
    def get_issue(self, key: str) -> JiraIssue: ...

    def board_issues(self, limit: int = 20) -> list[JiraIssue]: ...

    def search(self, text: str, limit: int = 20) -> list[JiraIssue]: ...
