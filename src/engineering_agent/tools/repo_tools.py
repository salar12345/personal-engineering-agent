"""Read, search and edit one local checkout. Paths cannot leave it or touch .git."""

from __future__ import annotations

import os
import re
from pathlib import Path

from engineering_agent.application.commands import ensure_inside
from engineering_agent.core.errors import PolicyError
from engineering_agent.domain.enums import Permission
from engineering_agent.domain.llm import ToolSpec
from engineering_agent.tools.port import Tool, WorkspaceContext

MAX_READ_LINES = 400
MAX_FILE_BYTES = 400_000
MAX_HITS = 60
_SKIP_DIRS = {".git", "node_modules", "vendor", ".venv", "venv", "__pycache__", "dist", "build"}

REPO_EDIT = "repo_edit_file"


def _target(root: Path, relative: object) -> Path:
    raw = str(relative or "").strip().lstrip("/")
    if ".git" in Path(raw).parts:
        raise PolicyError("the .git folder is off limits")
    return ensure_inside(root, root / raw)


def _relative(root: Path, path: Path) -> str:
    return str(path.relative_to(root.resolve()))


def _walk(root: Path, start: Path) -> list[Path]:
    found: list[Path] = []
    for directory, folders, files in os.walk(start):
        folders[:] = sorted(name for name in folders if name not in _SKIP_DIRS)
        for name in sorted(files):
            found.append(Path(directory) / name)
    return found


def repo_tools(root: Path, *, writable: bool) -> list[Tool]:
    """Tools over the checkout at `root`. Edits exist only when `writable` is true."""

    def list_files(ctx: WorkspaceContext, arguments: dict[str, object]) -> str:
        _ = ctx
        start = _target(root, arguments.get("path") or "")
        if not start.is_dir():
            raise PolicyError("that folder does not exist")
        names = [_relative(root, path) for path in _walk(root, start)]
        shown = names[:300]
        more = f"\n... {len(names) - len(shown)} more" if len(names) > len(shown) else ""
        return "\n".join(shown) + more

    def read_file(ctx: WorkspaceContext, arguments: dict[str, object]) -> str:
        _ = ctx
        path = _target(root, arguments.get("path"))
        if not path.is_file():
            raise PolicyError("that file does not exist")
        if path.stat().st_size > MAX_FILE_BYTES:
            raise PolicyError("the file is too large to read")
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        first = max(int(str(arguments.get("start_line") or 1)), 1)
        last = min(first + MAX_READ_LINES - 1, len(lines))
        body = "\n".join(f"{number}: {lines[number - 1]}" for number in range(first, last + 1))
        tail = f"\n... file has {len(lines)} lines" if last < len(lines) else ""
        return body + tail

    def search(ctx: WorkspaceContext, arguments: dict[str, object]) -> str:
        _ = ctx
        needle = str(arguments.get("text") or "")
        if not needle.strip():
            raise PolicyError("search text is empty")
        pattern = re.compile(re.escape(needle), re.IGNORECASE)
        hits: list[str] = []
        for path in _walk(root, root.resolve()):
            if path.stat().st_size > MAX_FILE_BYTES:
                continue
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except (UnicodeDecodeError, OSError):
                continue
            for number, line in enumerate(lines, start=1):
                if pattern.search(line):
                    hits.append(f"{_relative(root, path)}:{number}: {line.strip()[:200]}")
                    if len(hits) >= MAX_HITS:
                        return "\n".join(hits) + "\n... more matches not shown"
        return "\n".join(hits) or "no matches"

    def edit_file(ctx: WorkspaceContext, arguments: dict[str, object]) -> str:
        _ = ctx
        path = _target(root, arguments.get("path"))
        old = str(arguments.get("old_text") or "")
        new = str(arguments.get("new_text") or "")
        if not path.exists():
            if old:
                raise PolicyError("that file does not exist")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(new, encoding="utf-8")
            return f"created {_relative(root, path)}"
        content = path.read_text(encoding="utf-8")
        count = content.count(old) if old else 0
        if count != 1:
            raise PolicyError(
                f"old_text must appear exactly once in the file; it appears {count} times"
            )
        path.write_text(content.replace(old, new, 1), encoding="utf-8")
        return f"edited {_relative(root, path)}"

    def spec(
        name: str, description: str, parameters: dict[str, object], permission: Permission
    ) -> ToolSpec:
        return ToolSpec(
            name=name, description=description, parameters=parameters, permission=permission
        )

    tools = [
        Tool(
            spec(
                "repo_list_files",
                "List files of the service repository, optionally under one folder.",
                {"type": "object", "properties": {"path": {"type": "string"}}},
                Permission.read,
            ),
            list_files,
        ),
        Tool(
            spec(
                "repo_read_file",
                f"Read up to {MAX_READ_LINES} numbered lines of one repository file.",
                {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "start_line": {"type": "integer"},
                    },
                    "required": ["path"],
                },
                Permission.read,
            ),
            read_file,
        ),
        Tool(
            spec(
                "repo_search",
                "Find lines containing a text (case-insensitive) in the repository.",
                {
                    "type": "object",
                    "properties": {"text": {"type": "string"}},
                    "required": ["text"],
                },
                Permission.read,
            ),
            search,
        ),
    ]
    if writable:
        tools.append(
            Tool(
                spec(
                    REPO_EDIT,
                    "Replace old_text (which must appear exactly once) with new_text in one "
                    "file. With an empty old_text on a missing path, create the file.",
                    {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "old_text": {"type": "string"},
                            "new_text": {"type": "string"},
                        },
                        "required": ["path", "old_text", "new_text"],
                    },
                    Permission.write,
                ),
                edit_file,
            )
        )
    return tools
