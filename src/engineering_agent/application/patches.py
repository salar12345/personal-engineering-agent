"""Apply a single-file unified diff inside a worktree. No shell is involved."""

from __future__ import annotations

from pathlib import Path

from engineering_agent.application.commands import ensure_inside
from engineering_agent.core.errors import PolicyError


def apply_unified_diff(root: Path, diff_text: str) -> Path:
    lines = diff_text.splitlines()
    target: Path | None = None
    hunks: list[list[str]] = []
    current: list[str] = []
    for line in lines:
        if line.startswith("+++ "):
            raw = line[4:].strip()
            if raw.startswith("b/"):
                raw = raw[2:]
            if raw.startswith("/") or ".." in Path(raw).parts:
                raise PolicyError("diff path escapes the worktree")
            target = ensure_inside(root, root / raw)
            continue
        if line.startswith("@@"):
            if current:
                hunks.append(current)
            current = [line]
            continue
        if current:
            current.append(line)
    if current:
        hunks.append(current)
    if target is None:
        raise PolicyError("diff has no target file")
    original = (
        target.read_text(encoding="utf-8").splitlines(keepends=True) if target.exists() else []
    )
    updated = _apply_hunks(original, hunks)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("".join(updated), encoding="utf-8")
    return target


def _apply_hunks(original: list[str], hunks: list[list[str]]) -> list[str]:
    result: list[str] = []
    cursor = 0
    for hunk in hunks:
        header = hunk[0]
        old_start = int(header.split(" ")[1].split(",")[0].lstrip("-"))
        prefix_end = max(old_start - 1, 0)
        result.extend(original[cursor:prefix_end])
        cursor = prefix_end
        for line in hunk[1:]:
            if line.startswith("\\"):
                continue
            if line.startswith("-"):
                expected = _with_newline(line[1:])
                if cursor >= len(original) or (
                    original[cursor] != expected and original[cursor].rstrip("\n") != line[1:]
                ):
                    raise PolicyError("diff does not match the file")
                cursor += 1
            elif line.startswith("+"):
                result.append(_with_newline(line[1:]))
            elif line.startswith(" "):
                expected = _with_newline(line[1:])
                if cursor >= len(original) or (
                    original[cursor] != expected and original[cursor].rstrip("\n") != line[1:]
                ):
                    raise PolicyError("diff does not match the file")
                result.append(original[cursor])
                cursor += 1
            else:
                raise PolicyError("unsupported diff line")
    result.extend(original[cursor:])
    return result


def _with_newline(text: str) -> str:
    return text if text.endswith("\n") else text + "\n"
