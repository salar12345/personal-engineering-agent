"""Jira issue facts returned to the agent. They contain no credentials."""

from __future__ import annotations

from pydantic import BaseModel, Field


class JiraIssue(BaseModel):
    key: str
    summary: str
    status: str
    issue_type: str
    assignee: str
    priority: str = ""
    updated: str = ""
    description: str = ""
    url: str
    comments: list[str] = Field(default_factory=list)
