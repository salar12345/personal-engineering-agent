"""Read-only Jira tools. Issue keys outside the connected project are refused."""

from __future__ import annotations

import json

from engineering_agent.domain.enums import Permission
from engineering_agent.domain.llm import ToolSpec
from engineering_agent.integrations.jira.port import IssueTracker
from engineering_agent.tools.port import Tool, WorkspaceContext


def jira_tools(tracker: IssueTracker) -> list[Tool]:
    def spec(name: str, description: str, parameters: dict[str, object]) -> ToolSpec:
        return ToolSpec(
            name=name, description=description, parameters=parameters, permission=Permission.read
        )

    def issue(ctx: WorkspaceContext, arguments: dict[str, object]) -> str:
        _ = ctx
        return tracker.get_issue(str(arguments["key"])).model_dump_json()

    def board(ctx: WorkspaceContext, arguments: dict[str, object]) -> str:
        _ = ctx
        limit = int(str(arguments.get("limit") or 20))
        found = tracker.board_issues(limit)
        return json.dumps([item.model_dump() for item in found])

    def search(ctx: WorkspaceContext, arguments: dict[str, object]) -> str:
        _ = ctx
        found = tracker.search(
            str(arguments.get("text") or ""), int(str(arguments.get("limit") or 20))
        )
        return json.dumps([item.model_dump() for item in found])

    return [
        Tool(
            spec(
                "jira_get_issue",
                "Read one issue in the connected Jira project.",
                {
                    "type": "object",
                    "properties": {"key": {"type": "string"}},
                    "required": ["key"],
                },
            ),
            issue,
        ),
        Tool(
            spec(
                "jira_board_issues",
                "List recent issues on the connected Jira board.",
                {"type": "object", "properties": {"limit": {"type": "integer"}}},
            ),
            board,
        ),
        Tool(
            spec(
                "jira_search",
                "Search text inside the connected Jira project.",
                {
                    "type": "object",
                    "properties": {
                        "text": {"type": "string"},
                        "limit": {"type": "integer"},
                    },
                    "required": ["text"],
                },
            ),
            search,
        ),
    ]
