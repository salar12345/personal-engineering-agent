"""Select tools for a role. Write tools stay unregistered until the workspace allows writes."""

from __future__ import annotations

from engineering_agent.domain.enums import Permission, Role
from engineering_agent.domain.profiles import profile_tools
from engineering_agent.tools.port import Tool
from engineering_agent.tools.teams_tools import TEAMS_SEND


def select_tools(role: Role, tools: list[Tool], *, writes_enabled: bool) -> list[Tool]:
    allowed = set(profile_tools(role, writes_enabled=writes_enabled))
    selected: list[Tool] = []
    for tool in tools:
        if tool.name not in allowed and not (tool.name.startswith("brain_") and "brain" in allowed):
            continue
        if tool.permission == Permission.admin:
            continue
        if (
            tool.permission == Permission.write
            and not writes_enabled
            and tool.name != TEAMS_SEND
        ):
            continue
        selected.append(tool)
    return selected
