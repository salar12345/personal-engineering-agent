"""Tools forwarded to the company knowledge MCP server."""

from __future__ import annotations

from typing import Any, Protocol

from engineering_agent.domain.enums import Permission
from engineering_agent.domain.llm import ToolSpec
from engineering_agent.tools.port import Tool, WorkspaceContext

WRITE_TOOLS = frozenset({"report_gap"})


class BrainSource(Protocol):
    def list_tools(self) -> list[dict[str, Any]]: ...

    def call(self, name: str, arguments: dict[str, Any]) -> str: ...


def brain_tools(client: BrainSource) -> list[Tool]:
    tools: list[Tool] = []
    for remote in client.list_tools():
        name = str(remote["name"])
        schema = remote.get("inputSchema")
        parameters: dict[str, Any] = schema if isinstance(schema, dict) else {"type": "object"}
        spec = ToolSpec(
            name=f"brain_{name}",
            description=str(remote.get("description") or name),
            parameters=parameters,
            permission=Permission.write if name in WRITE_TOOLS else Permission.read,
        )

        def execute(
            ctx: WorkspaceContext,
            arguments: dict[str, object],
            remote_name: str = name,
        ) -> str:
            _ = ctx
            return client.call(remote_name, {str(key): value for key, value in arguments.items()})

        tools.append(Tool(spec, execute))
    return tools
