"""In-process tools. The runner enforces permission; tools do not."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID

from engineering_agent.domain.enums import Permission
from engineering_agent.domain.llm import ToolSpec


@dataclass(frozen=True)
class WorkspaceContext:
    workspace_id: UUID
    data_dir: str
    binding: dict[str, str]
    allow_wide_logs: bool = False


ToolFunc = Callable[[WorkspaceContext, dict[str, object]], str]


@dataclass
class Tool:
    spec: ToolSpec
    execute: ToolFunc

    @property
    def name(self) -> str:
        return self.spec.name

    @property
    def permission(self) -> Permission:
        return self.spec.permission
