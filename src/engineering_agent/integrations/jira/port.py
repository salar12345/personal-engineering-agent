"""Jira ports. The model cannot choose another site or project, and cannot create issues."""

from __future__ import annotations

from typing import Protocol

from engineering_agent.domain.jira import JiraIssue


class IssueTracker(Protocol):
    def get_issue(self, key: str) -> JiraIssue: ...

    def board_issues(self, limit: int = 20) -> list[JiraIssue]: ...

    def search(self, text: str, limit: int = 20) -> list[JiraIssue]: ...


class IssueCreator(Protocol):
    """Writes used only by an operator's click, never by a model tool."""

    def assignable_users(self, query: str = "", limit: int = 50) -> list[dict[str, str]]: ...

    def create_issue(
        self, *, summary: str, description: str, assignee: str, issue_type: str = "Task"
    ) -> JiraIssue: ...
