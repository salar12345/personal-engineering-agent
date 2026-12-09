"""Local worktree tools. The model cannot choose the clone URL or the destination."""

from __future__ import annotations

from pathlib import Path

from engineering_agent.application.commands import CommandRunner
from engineering_agent.application.patches import apply_unified_diff
from engineering_agent.domain.enums import Permission
from engineering_agent.domain.llm import ToolSpec
from engineering_agent.integrations.git.port import GitHosting
from engineering_agent.tools.port import Tool, WorkspaceContext


def worktree_tools(
    *,
    commands: CommandRunner,
    hosting: GitHosting | None,
    worktree_root_for: object,
) -> list[Tool]:
    def root_for(ctx: WorkspaceContext) -> Path:
        return Path(str(worktree_root_for(ctx.workspace_id)))  # type: ignore[operator]

    def prepare(ctx: WorkspaceContext, arguments: dict[str, object]) -> str:
        _ = arguments
        root = root_for(ctx)
        root.mkdir(parents=True, exist_ok=True)
        destination = root / ctx.binding["repo_name"]
        clone_url = ctx.binding["clone_url"]
        if destination.exists():
            return commands.run(["git", "fetch", "origin"], cwd=destination, root=root)
        return commands.run(
            ["git", "clone", "--", clone_url, str(destination)], cwd=root, root=root
        )

    def apply_patch(ctx: WorkspaceContext, arguments: dict[str, object]) -> str:
        root = root_for(ctx) / ctx.binding["repo_name"]
        path = apply_unified_diff(root, str(arguments.get("diff", "")))
        return str(path)

    def run_command(ctx: WorkspaceContext, arguments: dict[str, object]) -> str:
        argv = arguments.get("argv")
        if not isinstance(argv, list) or not all(isinstance(item, str) for item in argv):
            raise ValueError("argv must be a list of strings")
        extra = frozenset(
            item
            for item in (
                ctx.binding.get("extra_commands", "").split(",")
                if ctx.binding.get("extra_commands")
                else []
            )
            if item
        )
        root = root_for(ctx)
        cwd = root / ctx.binding["repo_name"]
        return commands.run([str(item) for item in argv], cwd=cwd, root=root, extra_commands=extra)

    def commit(ctx: WorkspaceContext, arguments: dict[str, object]) -> str:
        root = root_for(ctx)
        cwd = root / ctx.binding["repo_name"]
        commands.run(["git", "add", "-A"], cwd=cwd, root=root)
        return commands.run(
            ["git", "commit", "-m", str(arguments.get("message", "update"))], cwd=cwd, root=root
        )

    def push(ctx: WorkspaceContext, arguments: dict[str, object]) -> str:
        _ = arguments
        root = root_for(ctx)
        cwd = root / ctx.binding["repo_name"]
        branch = ctx.binding["source_branch"]
        return commands.run(["git", "push", "origin", branch], cwd=cwd, root=root)

    _ = hosting

    def spec(
        name: str, description: str, permission: Permission, parameters: dict[str, object]
    ) -> ToolSpec:
        return ToolSpec(
            name=name, description=description, parameters=parameters, permission=permission
        )

    return [
        Tool(
            spec(
                "prepare_worktree",
                "Clone or fetch the bound repository.",
                Permission.write,
                {"type": "object", "properties": {}},
            ),
            prepare,
        ),
        Tool(
            spec(
                "apply_patch",
                "Apply a unified diff inside the worktree.",
                Permission.write,
                {
                    "type": "object",
                    "properties": {"diff": {"type": "string"}},
                    "required": ["diff"],
                },
            ),
            apply_patch,
        ),
        Tool(
            spec(
                "run_command",
                "Run an allowlisted command.",
                Permission.write,
                {
                    "type": "object",
                    "properties": {"argv": {"type": "array", "items": {"type": "string"}}},
                    "required": ["argv"],
                },
            ),
            run_command,
        ),
        Tool(
            spec(
                "git_commit",
                "Commit the worktree.",
                Permission.write,
                {
                    "type": "object",
                    "properties": {"message": {"type": "string"}},
                    "required": ["message"],
                },
            ),
            commit,
        ),
        Tool(
            spec(
                "git_push",
                "Push the task branch.",
                Permission.write,
                {"type": "object", "properties": {}},
            ),
            push,
        ),
    ]
