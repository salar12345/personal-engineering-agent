"""SQL repositories. Callers open a unit of work so the workspace scope is set."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

from sqlalchemy import select, text
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from engineering_agent.application.knowledge import reciprocal_rank_fusion
from engineering_agent.core.errors import SecretNotFound, WorkspaceNotFound
from engineering_agent.domain.enums import (
    Permission,
    WorkspaceKind,
    WorkspaceStatus,
)
from engineering_agent.domain.records import SecretRecord, WorkspaceView
from engineering_agent.persistence.orm import (
    AUDIT_METADATA_KEYS,
    AuditEventRow,
    KnowledgeChunkRow,
    KnowledgeDocumentRow,
    SecretRow,
    WorkspacePolicyRow,
    WorkspaceRow,
)
from engineering_agent.persistence.session import bind_scope


def _view(row: WorkspaceRow, policy: WorkspacePolicyRow) -> WorkspaceView:
    return WorkspaceView(
        id=row.id,
        name=row.name,
        slug=row.slug,
        kind=WorkspaceKind(row.kind),
        status=WorkspaceStatus(row.status),
        permission_ceiling=Permission(policy.permission_ceiling),
        allow_server_side_llm_storage=policy.allow_server_side_llm_storage,
        max_tool_result_bytes=policy.max_tool_result_bytes,
        payload_retention_days=policy.payload_retention_days,
    )


class WorkspaceRepository:
    def create(
        self,
        session: Session,
        *,
        name: str,
        slug: str,
        kind: WorkspaceKind,
    ) -> WorkspaceView:
        bind_scope(session, operator=True)
        workspace_id = uuid4()
        session.add(
            WorkspaceRow(
                id=workspace_id,
                name=name,
                slug=slug,
                kind=kind.value,
                status=WorkspaceStatus.active.value,
            )
        )
        session.flush()
        bind_scope(session, workspace_id=workspace_id)
        policy = WorkspacePolicyRow(
            workspace_id=workspace_id,
            permission_ceiling="read",
            allow_server_side_llm_storage=False,
            max_tool_result_bytes=32000,
            payload_retention_days=30,
        )
        session.add(policy)
        session.flush()
        return _view(session.get(WorkspaceRow, workspace_id), policy)  # type: ignore[arg-type]

    def list_all(self, session: Session) -> list[WorkspaceView]:
        bind_scope(session, operator=True)
        rows = session.scalars(select(WorkspaceRow).order_by(WorkspaceRow.name)).all()
        views: list[WorkspaceView] = []
        for row in rows:
            bind_scope(session, workspace_id=row.id)
            policy = session.get(WorkspacePolicyRow, row.id)
            bind_scope(session, operator=True)
            if policy is None:
                continue
            views.append(_view(row, policy))
        return views

    def get(self, session: Session, workspace_id: UUID) -> WorkspaceView:
        bind_scope(session, workspace_id=workspace_id)
        row = session.get(WorkspaceRow, workspace_id)
        policy = session.get(WorkspacePolicyRow, workspace_id)
        if row is None or policy is None:
            raise WorkspaceNotFound(str(workspace_id))
        return _view(row, policy)

    def set_status(
        self, session: Session, workspace_id: UUID, status: WorkspaceStatus
    ) -> WorkspaceView:
        bind_scope(session, workspace_id=workspace_id)
        row = session.get(WorkspaceRow, workspace_id)
        if row is None:
            raise WorkspaceNotFound(str(workspace_id))
        row.status = status.value
        session.flush()
        return self.get(session, workspace_id)

    def set_ceiling(
        self, session: Session, workspace_id: UUID, ceiling: Permission
    ) -> WorkspaceView:
        bind_scope(session, workspace_id=workspace_id)
        policy = session.get(WorkspacePolicyRow, workspace_id)
        if policy is None:
            raise WorkspaceNotFound(str(workspace_id))
        policy.permission_ceiling = ceiling.value
        session.flush()
        return self.get(session, workspace_id)

    def delete(self, session: Session, workspace_id: UUID) -> dict[str, int]:
        bind_scope(session, workspace_id=workspace_id)
        secret_count = session.execute(
            text("SELECT count(*) FROM secrets WHERE workspace_id = :id"),
            {"id": workspace_id},
        ).scalar_one()
        task_count = session.execute(
            text("SELECT count(*) FROM tasks WHERE workspace_id = :id"),
            {"id": workspace_id},
        ).scalar_one()
        session.execute(text("SELECT delete_workspace(:id)"), {"id": workspace_id})
        return {"count": int(secret_count) + int(task_count)}


class SecretRepository:
    def upsert(
        self,
        session: Session,
        *,
        workspace_id: UUID,
        purpose: str,
        ciphertext: bytes,
        nonce: bytes,
        key_version: int,
        integration_id: UUID | None = None,
    ) -> SecretRecord:
        bind_scope(session, workspace_id=workspace_id)
        existing = session.scalars(
            select(SecretRow).where(
                SecretRow.workspace_id == workspace_id,
                SecretRow.purpose == purpose,
                SecretRow.integration_id == integration_id,
            )
        ).first()
        if existing is None:
            existing = SecretRow(
                id=uuid4(),
                workspace_id=workspace_id,
                integration_id=integration_id,
                purpose=purpose,
                ciphertext=ciphertext,
                nonce=nonce,
                key_version=key_version,
            )
            session.add(existing)
        else:
            existing.ciphertext = ciphertext
            existing.nonce = nonce
            existing.key_version = key_version
            existing.rotated_at = datetime.now().astimezone()
        session.flush()
        return SecretRecord(
            id=existing.id,
            workspace_id=workspace_id,
            purpose=purpose,
            integration_id=integration_id,
            ciphertext=existing.ciphertext,
            nonce=existing.nonce,
            key_version=existing.key_version,
        )

    def get(
        self,
        session: Session,
        *,
        workspace_id: UUID,
        purpose: str,
        integration_id: UUID | None = None,
    ) -> SecretRecord:
        bind_scope(session, workspace_id=workspace_id)
        row = session.scalars(
            select(SecretRow).where(
                SecretRow.workspace_id == workspace_id,
                SecretRow.purpose == purpose,
                SecretRow.integration_id == integration_id,
            )
        ).first()
        if row is None:
            raise SecretNotFound(purpose)
        return SecretRecord(
            id=row.id,
            workspace_id=row.workspace_id,
            purpose=row.purpose,
            integration_id=row.integration_id,
            ciphertext=row.ciphertext,
            nonce=row.nonce,
            key_version=row.key_version,
        )


class AuditRepository:
    def write(
        self,
        session: Session,
        *,
        workspace_id: UUID | None,
        actor_user_id: UUID | None,
        action: str,
        target_type: str,
        target_id: str,
        metadata: dict[str, object],
    ) -> None:
        if workspace_id is None:
            bind_scope(session, operator=True)
        else:
            bind_scope(session, workspace_id=workspace_id)
        safe = {key: value for key, value in metadata.items() if key in AUDIT_METADATA_KEYS}
        session.add(
            AuditEventRow(
                id=uuid4(),
                workspace_id=workspace_id,
                actor_user_id=actor_user_id,
                action=action,
                target_type=target_type,
                target_id=target_id,
                metadata_json=safe,
            )
        )


class KnowledgeRepository:
    def add_document(
        self,
        session: Session,
        *,
        scope: str,
        workspace_id: UUID | None,
        title: str,
        source: str,
        content_hash: str,
        storage_path: str,
        embedding_model: str,
        chunks: list[str],
        embeddings: list[list[float]],
    ) -> UUID:
        if scope == "personal":
            bind_scope(session, operator=True)
        else:
            bind_scope(session, workspace_id=workspace_id)
        document_id = uuid4()
        session.add(
            KnowledgeDocumentRow(
                id=document_id,
                scope=scope,
                workspace_id=workspace_id,
                title=title,
                source=source,
                content_hash=content_hash,
                storage_path=storage_path,
                embedding_model=embedding_model,
            )
        )
        session.flush()
        for ordinal, (chunk, embedding) in enumerate(zip(chunks, embeddings, strict=True)):
            session.add(
                KnowledgeChunkRow(
                    id=uuid4(),
                    document_id=document_id,
                    scope=scope,
                    workspace_id=workspace_id,
                    ordinal=ordinal,
                    text=chunk,
                    embedding=embedding,
                )
            )
        return document_id

    def search(
        self, session: Session, workspace_id: UUID, query: str, embedding: list[float], limit: int
    ) -> list[str]:
        bind_scope(session, workspace_id=workspace_id)
        lexical = (
            session.execute(
                text(
                    """
                SELECT id::text
                FROM knowledge_chunks
                WHERE tsv @@ plainto_tsquery('english', :query)
                  AND (scope = 'personal' OR workspace_id = :workspace_id)
                ORDER BY ts_rank(tsv, plainto_tsquery('english', :query)) DESC
                LIMIT 20
                """
                ),
                {"query": query, "workspace_id": workspace_id},
            )
            .scalars()
            .all()
        )
        literal = "[" + ",".join(f"{value:.6f}" for value in embedding) + "]"
        semantic = (
            session.execute(
                text(
                    """
                SELECT id::text
                FROM knowledge_chunks
                WHERE scope = 'personal' OR workspace_id = :workspace_id
                ORDER BY embedding <=> CAST(:embedding AS vector)
                LIMIT 20
                """
                ),
                {"workspace_id": workspace_id, "embedding": literal},
            )
            .scalars()
            .all()
        )
        fused = reciprocal_rank_fusion([list(lexical), list(semantic)])[:limit]
        if not fused:
            return []
        rows = session.execute(
            text("SELECT id::text, text FROM knowledge_chunks WHERE id::text = ANY(:ids)"),
            {"ids": fused},
        ).all()
        by_id = {str(row[0]): str(row[1]) for row in rows}
        return [by_id[item] for item in fused if item in by_id]


class RetentionRepository:
    def expire_payloads(
        self, session: Session, workspace_id: UUID, days: int, now: datetime
    ) -> int:
        bind_scope(session, workspace_id=workspace_id)
        cutoff = now - timedelta(days=days)
        result = session.execute(
            text(
                """
                UPDATE tool_executions
                SET arguments_redacted = '{}'::jsonb,
                    result_redacted = '{"expired": true}'::jsonb
                WHERE workspace_id = :workspace_id
                  AND created_at < :cutoff
                  AND result_redacted <> '{"expired": true}'::jsonb
                """
            ),
            {"workspace_id": workspace_id, "cutoff": cutoff},
        )
        return int(cast(CursorResult[Any], result).rowcount or 0)

    def purge_audit(self, session: Session, before: datetime) -> int:
        removed = session.execute(
            text("SELECT purge_audit(:before)"), {"before": before}
        ).scalar_one()
        return int(removed)
