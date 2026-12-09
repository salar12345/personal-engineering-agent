"""Workspace-local fixtures used to prove the task loop before any vendor is connected."""

from __future__ import annotations

import json
import re
from pathlib import Path

from engineering_agent.core.errors import PolicyError
from engineering_agent.domain.enums import Permission
from engineering_agent.domain.llm import ToolSpec
from engineering_agent.tools.port import Tool, WorkspaceContext

_KEY = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


def _lookup_path(ctx: WorkspaceContext) -> Path:
    root = Path(ctx.data_dir).resolve()
    path = (root / "fixtures" / "lookup.json").resolve()
    if not path.is_relative_to(root):
        raise PolicyError("fixture path escapes the workspace")
    return path


def _load(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    loaded = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise PolicyError("fixture file must be an object")
    return {str(key): str(value) for key, value in loaded.items()}


def fixture_lookup(ctx: WorkspaceContext, arguments: dict[str, object]) -> str:
    key = str(arguments.get("key", ""))
    if not _KEY.match(key):
        raise PolicyError("fixture key is not allowed")
    data = _load(_lookup_path(ctx))
    return data.get(key, "not found")


def fixture_write(ctx: WorkspaceContext, arguments: dict[str, object]) -> str:
    key = str(arguments.get("key", ""))
    if not _KEY.match(key):
        raise PolicyError("fixture key is not allowed")
    path = _lookup_path(ctx)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = _load(path)
    data[key] = str(arguments.get("value", ""))
    path.write_text(json.dumps(data), encoding="utf-8")
    return "wrote"


def fixture_tools() -> list[Tool]:
    return [
        Tool(
            spec=ToolSpec(
                name="fixture_lookup",
                description="Read one key from the active workspace fixture file.",
                parameters={
                    "type": "object",
                    "properties": {"key": {"type": "string"}},
                    "required": ["key"],
                },
                permission=Permission.read,
            ),
            execute=fixture_lookup,
        ),
        Tool(
            spec=ToolSpec(
                name="fixture_write",
                description="Write one key in the active workspace fixture file.",
                parameters={
                    "type": "object",
                    "properties": {"key": {"type": "string"}, "value": {"type": "string"}},
                    "required": ["key", "value"],
                },
                permission=Permission.write,
            ),
            execute=fixture_write,
        ),
    ]
