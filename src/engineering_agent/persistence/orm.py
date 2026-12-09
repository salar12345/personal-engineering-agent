"""Relational models. Vector search stays in SQL next to these tables."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    LargeBinary,
    Text,
    Uuid,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class UserRow(Base):
    __tablename__ = "users"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    display_name: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class WorkspaceRow(Base):
    __tablename__ = "workspaces"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    slug: Mapped[str] = mapped_column(Text, unique=True)
    kind: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class WorkspacePolicyRow(Base):
    __tablename__ = "workspace_policies"
    workspace_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("workspaces.id"), primary_key=True)
    permission_ceiling: Mapped[str] = mapped_column(Text, default="read")
    allow_server_side_llm_storage: Mapped[bool] = mapped_column(Boolean, default=False)
    max_tool_result_bytes: Mapped[int] = mapped_column(Integer, default=32000)
    payload_retention_days: Mapped[int] = mapped_column(Integer, default=30)


class SecretRow(Base):
    __tablename__ = "secrets"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    workspace_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("workspaces.id"))
    integration_id: Mapped[UUID | None] = mapped_column(Uuid, nullable=True)
    purpose: Mapped[str] = mapped_column(Text)
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary)
    nonce: Mapped[bytes] = mapped_column(LargeBinary)
    key_version: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AuditEventRow(Base):
    __tablename__ = "audit_events"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    workspace_id: Mapped[UUID | None] = mapped_column(Uuid, nullable=True)
    actor_user_id: Mapped[UUID | None] = mapped_column(Uuid, nullable=True)
    action: Mapped[str] = mapped_column(Text)
    target_type: Mapped[str] = mapped_column(Text)
    target_id: Mapped[str] = mapped_column(Text)
    metadata_json: Mapped[dict[str, object]] = mapped_column("metadata", JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class KnowledgeDocumentRow(Base):
    __tablename__ = "knowledge_documents"
    __table_args__ = (
        CheckConstraint(
            "(scope = 'personal' AND workspace_id IS NULL) OR (scope = 'workspace' AND workspace_id IS NOT NULL)",
            name="knowledge_scope_workspace",
        ),
    )
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    scope: Mapped[str] = mapped_column(Text)
    workspace_id: Mapped[UUID | None] = mapped_column(Uuid, nullable=True)
    title: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text)
    content_hash: Mapped[str] = mapped_column(Text)
    storage_path: Mapped[str] = mapped_column(Text)
    embedding_model: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class KnowledgeChunkRow(Base):
    __tablename__ = "knowledge_chunks"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    document_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("knowledge_documents.id"))
    scope: Mapped[str] = mapped_column(Text)
    workspace_id: Mapped[UUID | None] = mapped_column(Uuid, nullable=True)
    ordinal: Mapped[int] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(Text)
    embedding: Mapped[list[float]] = mapped_column(Vector(384))


class ToolExecutionRow(Base):
    __tablename__ = "tool_executions"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    task_id: Mapped[UUID] = mapped_column(Uuid)
    workspace_id: Mapped[UUID] = mapped_column(Uuid)
    step_index: Mapped[int] = mapped_column(Integer)
    tool_name: Mapped[str] = mapped_column(Text)
    permission: Mapped[str] = mapped_column(Text)
    arguments_redacted: Mapped[dict[str, object]] = mapped_column(JSONB)
    result_redacted: Mapped[dict[str, object]] = mapped_column(JSONB)
    success: Mapped[bool] = mapped_column(Boolean)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class TaskRow(Base):
    __tablename__ = "tasks"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    workspace_id: Mapped[UUID] = mapped_column(Uuid)
    role: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    request: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    plan: Mapped[dict[str, object] | None] = mapped_column(JSONB, nullable=True)
    checkpoint: Mapped[dict[str, object]] = mapped_column(JSONB)
    checkpoint_version: Mapped[int] = mapped_column(Integer, default=1)
    model_snapshot: Mapped[dict[str, object]] = mapped_column(JSONB)
    binding: Mapped[dict[str, str]] = mapped_column(JSONB)
    report: Mapped[dict[str, object] | None] = mapped_column(JSONB, nullable=True)
    error_class: Mapped[str | None] = mapped_column(Text, nullable=True)


class ModelRow(Base):
    __tablename__ = "llm_models"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    provider_id: Mapped[UUID] = mapped_column(Uuid)
    model_key: Mapped[str] = mapped_column(Text)
    wire_protocol: Mapped[str] = mapped_column(Text)
    tool_calling: Mapped[str] = mapped_column(Text)
    structured_output: Mapped[str] = mapped_column(Text)
    vision: Mapped[bool] = mapped_column(Boolean)
    reasoning: Mapped[bool] = mapped_column(Boolean)
    parallel_tool_calls: Mapped[bool] = mapped_column(Boolean)
    requires_server_state: Mapped[bool] = mapped_column(Boolean)
    context_window: Mapped[int] = mapped_column(Integer)
    max_output_tokens: Mapped[int] = mapped_column(Integer)
    base_url: Mapped[str] = mapped_column(Text)


class ProviderRow(Base):
    __tablename__ = "llm_providers"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    key: Mapped[str] = mapped_column(Text)


class AssignmentRow(Base):
    __tablename__ = "workspace_model_assignments"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    workspace_id: Mapped[UUID] = mapped_column(Uuid)
    role: Mapped[str] = mapped_column(Text)
    model_id: Mapped[UUID] = mapped_column(Uuid)
    temperature: Mapped[float] = mapped_column(Float, default=0.2)


AUDIT_METADATA_KEYS = frozenset({"status", "count", "tool_name", "error_class", "kind", "slug"})
