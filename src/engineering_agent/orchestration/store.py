"""Task store protocol and the in-memory implementation used by tests and local fakes."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol
from uuid import UUID, uuid4

from engineering_agent.core.errors import NotFound
from engineering_agent.domain.enums import ApprovalStatus, Permission, TaskStatus
from engineering_agent.domain.records import ApprovalRecord, TaskRecord, ToolExecutionRecord


class TaskStore(Protocol):
    def add(self, task: TaskRecord) -> None: ...

    def save(self, task: TaskRecord) -> None: ...

    def get(self, workspace_id: UUID, task_id: UUID) -> TaskRecord: ...

    def other_running(self, task_id: UUID) -> int: ...

    def add_job(self, task: TaskRecord) -> None: ...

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
    ) -> ToolExecutionRecord: ...

    def find_tool_execution(
        self, workspace_id: UUID, task_id: UUID, step_index: int
    ) -> ToolExecutionRecord | None: ...

    def list_tool_execution_ids(self, workspace_id: UUID, task_id: UUID) -> set[UUID]: ...

    def list_tool_results(self, workspace_id: UUID, task_id: UUID) -> list[ToolExecutionRecord]: ...

    def add_approval(self, approval: ApprovalRecord) -> ApprovalRecord: ...

    def latest_approval(
        self, workspace_id: UUID, task_id: UUID, step_index: int
    ) -> ApprovalRecord | None: ...

    def decide_approval(
        self, workspace_id: UUID, approval_id: UUID, status: ApprovalStatus, decided_at: datetime
    ) -> ApprovalRecord: ...


class MemoryTaskStore:
    def __init__(self) -> None:
        self.tasks: dict[UUID, TaskRecord] = {}
        self.executions: list[ToolExecutionRecord] = []
        self.approvals: list[ApprovalRecord] = []
        self.jobs: list[UUID] = []

    def add(self, task: TaskRecord) -> None:
        self.tasks[task.id] = task

    def save(self, task: TaskRecord) -> None:
        self.tasks[task.id] = task

    def get(self, workspace_id: UUID, task_id: UUID) -> TaskRecord:
        task = self.tasks.get(task_id)
        if task is None or task.workspace_id != workspace_id:
            raise NotFound("task not found")
        return task

    def other_running(self, task_id: UUID) -> int:
        return sum(
            1
            for task in self.tasks.values()
            if task.id != task_id and task.status == TaskStatus.running
        )

    def add_job(self, task: TaskRecord) -> None:
        self.jobs.append(task.id)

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
            created_at=datetime.now().astimezone(),
        )
        _ = approved_at
        self.executions.append(record)
        return record

    def find_tool_execution(
        self, workspace_id: UUID, task_id: UUID, step_index: int
    ) -> ToolExecutionRecord | None:
        for record in self.executions:
            if (
                record.workspace_id == workspace_id
                and record.task_id == task_id
                and record.step_index == step_index
                and record.success
            ):
                return record
        return None

    def list_tool_execution_ids(self, workspace_id: UUID, task_id: UUID) -> set[UUID]:
        return {
            record.id
            for record in self.executions
            if record.workspace_id == workspace_id and record.task_id == task_id and record.success
        }

    def list_tool_results(self, workspace_id: UUID, task_id: UUID) -> list[ToolExecutionRecord]:
        return [
            record
            for record in self.executions
            if record.workspace_id == workspace_id and record.task_id == task_id
        ]

    def add_approval(self, approval: ApprovalRecord) -> ApprovalRecord:
        self.approvals.append(approval)
        return approval

    def latest_approval(
        self, workspace_id: UUID, task_id: UUID, step_index: int
    ) -> ApprovalRecord | None:
        matches = [
            item
            for item in self.approvals
            if item.workspace_id == workspace_id
            and item.task_id == task_id
            and item.step_index == step_index
        ]
        return matches[-1] if matches else None

    def decide_approval(
        self, workspace_id: UUID, approval_id: UUID, status: ApprovalStatus, decided_at: datetime
    ) -> ApprovalRecord:
        for item in self.approvals:
            if item.id == approval_id and item.workspace_id == workspace_id:
                updated = item.model_copy(update={"status": status, "decided_at": decided_at})
                self.approvals[self.approvals.index(item)] = updated
                return updated
        raise NotFound("approval not found")
