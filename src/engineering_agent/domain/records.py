"""Records the orchestrator and stores exchange. They are not ORM objects."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field

from engineering_agent.domain.enums import (
    ApprovalStatus,
    KnowledgeScope,
    Permission,
    Role,
    TaskStatus,
    WorkspaceKind,
    WorkspaceStatus,
)
from engineering_agent.domain.llm import ModelRef
from engineering_agent.domain.reports import Checkpoint, Plan


class WorkspaceView(BaseModel):
    id: UUID
    name: str
    slug: str
    kind: WorkspaceKind
    status: WorkspaceStatus
    permission_ceiling: Permission = Permission.read
    allow_server_side_llm_storage: bool = False
    max_tool_result_bytes: int = 32_000
    payload_retention_days: int = 30


class SecretRecord(BaseModel):
    id: UUID
    workspace_id: UUID
    purpose: str
    integration_id: UUID | None
    ciphertext: bytes
    nonce: bytes
    key_version: int


class ToolExecutionRecord(BaseModel):
    id: UUID
    task_id: UUID
    workspace_id: UUID
    step_index: int
    tool_name: str
    permission: Permission
    arguments_redacted: dict[str, object]
    result_redacted: dict[str, object]
    success: bool
    created_at: datetime | None = None


class ApprovalRecord(BaseModel):
    id: UUID
    workspace_id: UUID
    task_id: UUID
    step_index: int
    tool_name: str
    permission: Permission
    summary: str
    arguments: dict[str, object]
    status: ApprovalStatus
    expires_at: datetime
    decided_at: datetime | None = None


class TaskRecord(BaseModel):
    id: UUID
    workspace_id: UUID
    role: Role
    title: str
    request: str
    status: TaskStatus
    plan: Plan | None = None
    checkpoint: Checkpoint = Field(default_factory=Checkpoint)
    checkpoint_version: int = 1
    model_snapshot: ModelRef
    binding: dict[str, str] = Field(default_factory=dict)
    report: dict[str, object] | None = None
    error_class: str | None = None


class KnowledgeHit(BaseModel):
    document_id: UUID
    scope: KnowledgeScope
    workspace_id: UUID | None
    text: str
    score: float
