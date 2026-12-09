"""Git tools. Destination ids come from the task binding, not from the model."""

from __future__ import annotations

import json
from typing import Any

from engineering_agent.domain.enums import Permission
from engineering_agent.domain.git import ChangedFile
from engineering_agent.domain.llm import ToolSpec
from engineering_agent.integrations.git.budget import select_patches
from engineering_agent.integrations.git.port import GitHosting
from engineering_agent.tools.port import Tool, WorkspaceContext

_OBJECT: dict[str, Any] = {"type": "object", "properties": {}}


def _bound_change(ctx: WorkspaceContext, hosting: GitHosting) -> tuple[str, str]:
    return ctx.binding["repository_id"], ctx.binding["change_request_id"]


def git_tools(hosting: GitHosting, *, diff_budget_tokens: int = 24_000) -> list[Tool]:
    def get_change(ctx: WorkspaceContext, arguments: dict[str, object]) -> str:
        _ = arguments
        repo, number = _bound_change(ctx, hosting)
        change = hosting.get_change_request(repo, number)
        selected, skipped = select_patches(change.files, diff_budget_tokens)
        payload = change.model_dump()
        payload["files"] = [item.model_dump() for item in selected]
        payload["files_not_reviewed"] = skipped
        return json.dumps(payload)

    def list_files(ctx: WorkspaceContext, arguments: dict[str, object]) -> str:
        _ = arguments
        repo, number = _bound_change(ctx, hosting)
        change = hosting.get_change_request(repo, number)
        selected, skipped = select_patches(change.files, diff_budget_tokens)
        return json.dumps(
            {"reviewed": [item.model_dump() for item in selected], "files_not_reviewed": skipped}
        )

    def file_patch(ctx: WorkspaceContext, arguments: dict[str, object]) -> str:
        repo, number = _bound_change(ctx, hosting)
        change = hosting.get_change_request(repo, number)
        selected, skipped = select_patches(change.files, diff_budget_tokens)
        path = str(arguments.get("path", ""))
        for item in selected:
            if item.path == path:
                return item.patch or ""
        return json.dumps({"files_not_reviewed": skipped, "path": path})

    def comments(ctx: WorkspaceContext, arguments: dict[str, object]) -> str:
        _ = arguments
        repo, number = _bound_change(ctx, hosting)
        return json.dumps([item.model_dump() for item in hosting.list_comments(repo, number)])

    def checks(ctx: WorkspaceContext, arguments: dict[str, object]) -> str:
        _ = arguments
        repo, number = _bound_change(ctx, hosting)
        return json.dumps([item.model_dump() for item in hosting.list_checks(repo, number)])

    def compare(ctx: WorkspaceContext, arguments: dict[str, object]) -> str:
        repo = ctx.binding.get("repository_id", "")
        paths = hosting.compare(
            repo, str(arguments.get("base", "main")), str(arguments.get("head", "HEAD"))
        )
        return json.dumps(paths)

    def publish(ctx: WorkspaceContext, arguments: dict[str, object]) -> str:
        repo, number = _bound_change(ctx, hosting)
        comment = hosting.publish_review_comment(repo, number, str(arguments.get("body", "")))
        return comment.body

    def open_change(ctx: WorkspaceContext, arguments: dict[str, object]) -> str:
        change = hosting.create_change_request(
            ctx.binding["repository_id"],
            title=str(arguments.get("title", "")),
            body=str(arguments.get("body", "")),
            source_branch=ctx.binding["source_branch"],
            target_branch=ctx.binding["target_branch"],
        )
        return change.id

    def spec(
        name: str,
        description: str,
        permission: Permission,
        parameters: dict[str, Any] | None = None,
    ) -> ToolSpec:
        return ToolSpec(
            name=name,
            description=description,
            parameters=parameters or _OBJECT,
            permission=permission,
        )

    return [
        Tool(
            spec("git_get_change_request", "Read the bound change request.", Permission.read),
            get_change,
        ),
        Tool(
            spec(
                "git_list_changed_files",
                "List changed files inside the diff budget.",
                Permission.read,
            ),
            list_files,
        ),
        Tool(
            spec(
                "git_get_file_patch",
                "Read one reviewed patch.",
                Permission.read,
                {
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                },
            ),
            file_patch,
        ),
        Tool(spec("git_list_comments", "Read review comments.", Permission.read), comments),
        Tool(spec("git_list_checks", "Read CI status.", Permission.read), checks),
        Tool(
            spec(
                "git_compare",
                "List paths between two refs.",
                Permission.read,
                {
                    "type": "object",
                    "properties": {"base": {"type": "string"}, "head": {"type": "string"}},
                },
            ),
            compare,
        ),
        Tool(
            spec(
                "publish_review_comment",
                "Publish a comment on the bound change request after approval.",
                Permission.write,
                {
                    "type": "object",
                    "properties": {"body": {"type": "string"}},
                    "required": ["body"],
                },
            ),
            publish,
        ),
        Tool(
            spec(
                "open_change_request",
                "Open a change request for the bound repository after approval.",
                Permission.write,
                {
                    "type": "object",
                    "properties": {"title": {"type": "string"}, "body": {"type": "string"}},
                    "required": ["title", "body"],
                },
            ),
            open_change,
        ),
    ]


def reviewed_files(files: list[ChangedFile], budget: int) -> tuple[list[ChangedFile], list[str]]:
    return select_patches(files, budget)
