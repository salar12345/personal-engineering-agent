"""Postgres-backed task store. Each call commits so a crash can resume from the checkpoint."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from engineering_agent.core.errors import NotFound
from engineering_agent.domain.enums import ApprovalStatus, JobStatus, Permission, Role, TaskStatus
from engineering_agent.domain.llm import ModelRef
from engineering_agent.domain.records import ApprovalRecord, TaskRecord, ToolExecutionRecord
from engineering_agent.domain.reports import Checkpoint, Plan
from engineering_agent.persistence.orm import TaskRow
from engineering_agent.persistence.session import unit_of_work


def _to_record(row: TaskRow) -> TaskRecord:
    plan = Plan.model_validate(row.plan) if row.plan else None
    return TaskRecord(
        id=row.id,
        workspace_id=row.workspace_id,
        role=Role(row.role),
        title=row.title,
        request=row.request,
        status=TaskStatus(row.status),
        plan=plan,
        checkpoint=Checkpoint.model_validate(row.checkpoint),
        checkpoint_version=row.checkpoint_version,
        model_snapshot=ModelRef.model_validate(row.model_snapshot),
        binding=dict(row.binding or {}),
        report=row.report,
        error_class=row.error_class,
    )


def _write(row: TaskRow, task: TaskRecord) -> None:
    row.role = task.role.value
    row.title = task.title
    row.request = task.request
    row.status = task.status.value
    row.plan = task.plan.model_dump(mode="json") if task.plan else None
    row.checkpoint = task.checkpoint.model_dump(mode="json")
    row.checkpoint_version = task.checkpoint_version
    row.model_snapshot = task.model_snapshot.model_dump(mode="json")
    row.binding = task.binding
    row.report = task.report
    row.error_class = task.error_class


class SqlTaskStore:
    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory

    def add(self, task: TaskRecord) -> None:
        with unit_of_work(self._factory, workspace_id=task.workspace_id) as session:
            row = TaskRow(
                id=task.id,
                workspace_id=task.workspace_id,
                role=task.role.value,
                title=task.title,
                request=task.request,
                status=task.status.value,
                plan=None,
                checkpoint=task.checkpoint.model_dump(mode="json"),
                checkpoint_version=task.checkpoint_version,
                model_snapshot=task.model_snapshot.model_dump(mode="json"),
                binding=task.binding,
                report=None,
            )
            session.add(row)

    def save(self, task: TaskRecord) -> None:
        with unit_of_work(self._factory, workspace_id=task.workspace_id) as session:
            row = session.get(TaskRow, task.id)
            if row is None or row.workspace_id != task.workspace_id:
                raise NotFound("task not found")
            _write(row, task)

    def get(self, workspace_id: UUID, task_id: UUID) -> TaskRecord:
        with unit_of_work(self._factory, workspace_id=workspace_id) as session:
            row = session.get(TaskRow, task_id)
            if row is None or row.workspace_id != workspace_id:
                raise NotFound("task not found")
            return _to_record(row)

    def other_running(self, task_id: UUID) -> int:
        with unit_of_work(self._factory, operator=True) as session:
            value = session.execute(
                text("SELECT count_running_tasks(:id)"), {"id": task_id}
            ).scalar_one()
            return int(value)

    def add_job(self, task: TaskRecord) -> None:
        with unit_of_work(self._factory, workspace_id=task.workspace_id) as session:
            session.execute(
                text(
                    """
                    INSERT INTO jobs (id, workspace_id, task_id, status)
                    SELECT :id, :workspace_id, :task_id, :status
                    WHERE NOT EXISTS (SELECT 1 FROM jobs WHERE task_id = :task_id)
                    """
                ),
                {
                    "id": uuid4(),
                    "workspace_id": task.workspace_id,
                    "task_id": task.id,
                    "status": JobStatus.queued.value,
                },
            )

    def add_tool_execution(
        self,
        *,
        task: TaskRecord,
        step_index: int,
        tool_name: str,
        permission: Permission,
        arguments: dict[str, object],
        result: dict[str, object],
        success: bool,
        approved_at: datetime | None,
    ) -> ToolExecutionRecord:
        record = ToolExecutionRecord(
            id=uuid4(),
            task_id=task.id,
            workspace_id=task.workspace_id,
            step_index=step_index,
            tool_name=tool_name,
            permission=permission,
            arguments_redacted=arguments,
            result_redacted=result,
            success=success,
            created_at=datetime.now(UTC),
        )
        with unit_of_work(self._factory, workspace_id=task.workspace_id) as session:
            session.execute(
                text(
                    """
                    INSERT INTO tool_executions (
                      id, task_id, workspace_id, step_index, tool_name, permission,
                      arguments_redacted, result_redacted, success, latency_ms, approved_at, created_at
                    ) VALUES (
                      :id, :task_id, :workspace_id, :step_index, :tool_name, :permission,
                      CAST(:arguments AS jsonb), CAST(:result AS jsonb), :success, 0, :approved_at, :created_at
                    )
                    """
                ),
                {
                    "id": record.id,
                    "task_id": task.id,
                    "workspace_id": task.workspace_id,
                    "step_index": step_index,
                    "tool_name": tool_name,
                    "permission": permission.value,
                    "arguments": json.dumps(arguments),
                    "result": json.dumps(result),
                    "success": success,
                    "approved_at": approved_at,
                    "created_at": record.created_at,
                },
            )
        return record

    def find_tool_execution(
        self, workspace_id: UUID, task_id: UUID, step_index: int
    ) -> ToolExecutionRecord | None:
        rows = self._executions(workspace_id, task_id)
        for record in rows:
            if record.step_index == step_index and record.success:
                return record
        return None

    def list_tool_execution_ids(self, workspace_id: UUID, task_id: UUID) -> set[UUID]:
        return {record.id for record in self._executions(workspace_id, task_id) if record.success}

    def list_tool_results(self, workspace_id: UUID, task_id: UUID) -> list[ToolExecutionRecord]:
        return self._executions(workspace_id, task_id)

    def add_approval(self, approval: ApprovalRecord) -> ApprovalRecord:
        with unit_of_work(self._factory, workspace_id=approval.workspace_id) as session:
            session.execute(
                text(
                    """
                    INSERT INTO approval_requests (
                      id, workspace_id, task_id, step_index, tool_name, permission,
                      summary, arguments, status, expires_at
                    ) VALUES (
                      :id, :workspace_id, :task_id, :step_index, :tool_name, :permission,
                      :summary, CAST(:arguments AS jsonb), :status, :expires_at
                    )
                    """
                ),
                {
                    "id": approval.id,
                    "workspace_id": approval.workspace_id,
                    "task_id": approval.task_id,
                    "step_index": approval.step_index,
                    "tool_name": approval.tool_name,
                    "permission": approval.permission.value,
                    "summary": approval.summary,
                    "arguments": json.dumps(approval.arguments),
                    "status": approval.status.value,
                    "expires_at": approval.expires_at,
                },
            )
        return approval

    def latest_approval(
        self, workspace_id: UUID, task_id: UUID, step_index: int
    ) -> ApprovalRecord | None:
        with unit_of_work(self._factory, workspace_id=workspace_id) as session:
            row = (
                session.execute(
                    text(
                        """
                    SELECT id, workspace_id, task_id, step_index, tool_name, permission,
                           summary, arguments, status, expires_at, decided_at
                    FROM approval_requests
                    WHERE workspace_id = :workspace_id AND task_id = :task_id AND step_index = :step_index
                    ORDER BY expires_at DESC
                    LIMIT 1
                    """
                    ),
                    {"workspace_id": workspace_id, "task_id": task_id, "step_index": step_index},
                )
                .mappings()
                .first()
            )
        if row is None:
            return None
        return self._approval(row)

    def decide_approval(
        self, workspace_id: UUID, approval_id: UUID, status: ApprovalStatus, decided_at: datetime
    ) -> ApprovalRecord:
        with unit_of_work(self._factory, workspace_id=workspace_id) as session:
            session.execute(
                text(
                    """
                    UPDATE approval_requests
                    SET status = :status, decided_at = :decided_at
                    WHERE id = :id AND workspace_id = :workspace_id
                    """
                ),
                {
                    "status": status.value,
                    "decided_at": decided_at,
                    "id": approval_id,
                    "workspace_id": workspace_id,
                },
            )
            row = (
                session.execute(
                    text(
                        """
                    SELECT id, workspace_id, task_id, step_index, tool_name, permission,
                           summary, arguments, status, expires_at, decided_at
                    FROM approval_requests WHERE id = :id
                    """
                    ),
                    {"id": approval_id},
                )
                .mappings()
                .first()
            )
        if row is None:
            raise NotFound("approval not found")
        return self._approval(row)

    def _executions(self, workspace_id: UUID, task_id: UUID) -> list[ToolExecutionRecord]:
        with unit_of_work(self._factory, workspace_id=workspace_id) as session:
            rows = (
                session.execute(
                    text(
                        """
                    SELECT id, task_id, workspace_id, step_index, tool_name, permission,
                           arguments_redacted, result_redacted, success, created_at
                    FROM tool_executions
                    WHERE workspace_id = :workspace_id AND task_id = :task_id
                    ORDER BY created_at
                    """
                    ),
                    {"workspace_id": workspace_id, "task_id": task_id},
                )
                .mappings()
                .all()
            )
        return [
            ToolExecutionRecord(
                id=row["id"],
                task_id=row["task_id"],
                workspace_id=row["workspace_id"],
                step_index=row["step_index"],
                tool_name=row["tool_name"],
                permission=Permission(row["permission"]),
                arguments_redacted=dict(row["arguments_redacted"]),
                result_redacted=dict(row["result_redacted"]),
                success=row["success"],
                created_at=row["created_at"],
            )
            for row in rows
        ]

    @staticmethod
    def _approval(row: Mapping[Any, Any]) -> ApprovalRecord:
        data = dict(row)
        return ApprovalRecord(
            id=data["id"],
            workspace_id=data["workspace_id"],
            task_id=data["task_id"],
            step_index=data["step_index"],
            tool_name=data["tool_name"],
            permission=Permission(data["permission"]),
            summary=data["summary"],
            arguments=dict(data["arguments"] or {}),
            status=ApprovalStatus(data["status"]),
            expires_at=data["expires_at"],
            decided_at=data["decided_at"],
        )
