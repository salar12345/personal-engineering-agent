"""Workspace, secret, knowledge, and retention services."""

from __future__ import annotations

import hashlib
import re
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy.orm import Session, sessionmaker

from engineering_agent.application.knowledge import EmbeddingPort, chunk_text
from engineering_agent.core.config import AppPaths
from engineering_agent.core.errors import WorkspaceNotFound
from engineering_agent.domain.enums import (
    KnowledgeScope,
    Permission,
    WorkspaceKind,
    WorkspaceStatus,
)
from engineering_agent.domain.records import WorkspaceView
from engineering_agent.persistence.repositories.sql import (
    AuditRepository,
    KnowledgeRepository,
    RetentionRepository,
    SecretRepository,
    WorkspaceRepository,
)
from engineering_agent.persistence.session import unit_of_work
from engineering_agent.secrets.cipher import Cipher

_SLUG = re.compile(r"[^a-z0-9]+")


def slugify(name: str) -> str:
    slug = _SLUG.sub("-", name.lower()).strip("-")
    if not slug:
        raise ValueError("workspace name is empty")
    return slug


class WorkspaceService:
    def __init__(
        self,
        factory: sessionmaker[Session],
        paths: AppPaths,
        actor_id: UUID,
    ) -> None:
        self._factory = factory
        self._paths = paths
        self._actor_id = actor_id
        self._workspaces = WorkspaceRepository()
        self._audit = AuditRepository()

    def create(self, name: str, kind: WorkspaceKind) -> WorkspaceView:
        with unit_of_work(self._factory, operator=True) as session:
            view = self._workspaces.create(session, name=name, slug=slugify(name), kind=kind)
            self._audit.write(
                session,
                workspace_id=view.id,
                actor_user_id=self._actor_id,
                action="workspace.create",
                target_type="workspace",
                target_id=str(view.id),
                metadata={"status": view.status.value, "slug": view.slug, "kind": view.kind.value},
            )
        directory = self._paths.workspace_dir(str(view.id))
        (directory / "fixtures").mkdir(parents=True, exist_ok=True)
        (directory / "inbox").mkdir(parents=True, exist_ok=True)
        return view

    def list_workspaces(self) -> list[WorkspaceView]:
        with unit_of_work(self._factory, operator=True) as session:
            return self._workspaces.list_all(session)

    def get(self, workspace_id: UUID) -> WorkspaceView:
        with unit_of_work(self._factory, workspace_id=workspace_id) as session:
            return self._workspaces.get(session, workspace_id)

    def set_status(self, workspace_id: UUID, status: WorkspaceStatus) -> WorkspaceView:
        with unit_of_work(self._factory, workspace_id=workspace_id) as session:
            view = self._workspaces.set_status(session, workspace_id, status)
            self._audit.write(
                session,
                workspace_id=workspace_id,
                actor_user_id=self._actor_id,
                action="workspace.status",
                target_type="workspace",
                target_id=str(workspace_id),
                metadata={"status": status.value},
            )
            return view

    def set_ceiling(self, workspace_id: UUID, ceiling: Permission) -> WorkspaceView:
        with unit_of_work(self._factory, workspace_id=workspace_id) as session:
            return self._workspaces.set_ceiling(session, workspace_id, ceiling)

    def delete(self, workspace_id: UUID) -> None:
        with unit_of_work(self._factory, workspace_id=workspace_id) as session:
            counts = self._workspaces.delete(session, workspace_id)
            self._audit.write(
                session,
                workspace_id=workspace_id,
                actor_user_id=self._actor_id,
                action="workspace.delete",
                target_type="workspace",
                target_id=str(workspace_id),
                metadata={"status": "deleted", "count": counts["count"]},
            )
        shutil.rmtree(self._paths.workspace_dir(str(workspace_id)), ignore_errors=True)
        shutil.rmtree(self._paths.worktree_root(str(workspace_id)), ignore_errors=True)

    def require_active(self, workspace_id: UUID) -> WorkspaceView:
        view = self.get(workspace_id)
        if view.status != WorkspaceStatus.active:
            from engineering_agent.core.errors import WorkspaceInactive

            raise WorkspaceInactive(view.slug)
        return view


class SecretService:
    def __init__(self, factory: sessionmaker[Session], cipher: Cipher, actor_id: UUID) -> None:
        self._factory = factory
        self._cipher = cipher
        self._actor_id = actor_id
        self._secrets = SecretRepository()
        self._audit = AuditRepository()

    def set_secret(self, workspace_id: UUID, purpose: str, plaintext: str) -> None:
        ciphertext, nonce = self._cipher.encrypt(plaintext)
        with unit_of_work(self._factory, workspace_id=workspace_id) as session:
            self._secrets.upsert(
                session,
                workspace_id=workspace_id,
                purpose=purpose,
                ciphertext=ciphertext,
                nonce=nonce,
                key_version=self._cipher.key_version,
            )
            self._audit.write(
                session,
                workspace_id=workspace_id,
                actor_user_id=self._actor_id,
                action=f"secret.set.{purpose}",
                target_type="secret",
                target_id=purpose,
                metadata={"status": "set"},
            )

    def reveal(self, workspace_id: UUID, purpose: str) -> str:
        with unit_of_work(self._factory, workspace_id=workspace_id) as session:
            record = self._secrets.get(session, workspace_id=workspace_id, purpose=purpose)
        return self._cipher.decrypt(record.ciphertext, record.nonce)

    def ciphertext(self, workspace_id: UUID, purpose: str) -> bytes:
        with unit_of_work(self._factory, workspace_id=workspace_id) as session:
            return self._secrets.get(session, workspace_id=workspace_id, purpose=purpose).ciphertext


class KnowledgeService:
    def __init__(
        self,
        factory: sessionmaker[Session],
        paths: AppPaths,
        embedder: EmbeddingPort,
    ) -> None:
        self._factory = factory
        self._paths = paths
        self._embedder = embedder
        self._knowledge = KnowledgeRepository()

    def ingest_file(
        self, path: Path, *, workspace_id: UUID | None, title: str | None = None
    ) -> UUID:
        text = path.read_text(encoding="utf-8")
        scope = KnowledgeScope.personal if workspace_id is None else KnowledgeScope.workspace
        destination_root = (
            self._paths.personal_knowledge_dir()
            if workspace_id is None
            else self._paths.workspace_dir(str(workspace_id)) / "knowledge"
        )
        document_id = uuid4()
        destination_root.mkdir(parents=True, exist_ok=True)
        storage = destination_root / f"{document_id}.txt"
        storage.write_text(text, encoding="utf-8")
        chunks = chunk_text(text)
        embeddings = self._embedder.embed(chunks) if chunks else []
        with unit_of_work(
            self._factory,
            workspace_id=workspace_id,
            operator=workspace_id is None,
        ) as session:
            return self._knowledge.add_document(
                session,
                scope=scope.value,
                workspace_id=workspace_id,
                title=title or path.name,
                source="file",
                content_hash=hashlib.sha256(text.encode("utf-8")).hexdigest(),
                storage_path=str(storage),
                embedding_model=self._embedder.model_name,
                chunks=chunks,
                embeddings=embeddings,
            )

    def promote_summary(self, workspace_id: UUID, summary: str) -> UUID:
        cleaned = summary.strip()
        return self._ingest_text(workspace_id, cleaned, source="promotion", title="task summary")

    def _ingest_text(self, workspace_id: UUID, text: str, *, source: str, title: str) -> UUID:
        chunks = chunk_text(text)
        embeddings = self._embedder.embed(chunks) if chunks else []
        storage = self._paths.workspace_dir(str(workspace_id)) / "knowledge"
        storage.mkdir(parents=True, exist_ok=True)
        document_id = uuid4()
        path = storage / f"{document_id}.txt"
        path.write_text(text, encoding="utf-8")
        with unit_of_work(self._factory, workspace_id=workspace_id) as session:
            return self._knowledge.add_document(
                session,
                scope=KnowledgeScope.workspace.value,
                workspace_id=workspace_id,
                title=title,
                source=source,
                content_hash=hashlib.sha256(text.encode("utf-8")).hexdigest(),
                storage_path=str(path),
                embedding_model=self._embedder.model_name,
                chunks=chunks,
                embeddings=embeddings,
            )

    def search(self, workspace_id: UUID, query: str, limit: int = 5) -> list[str]:
        embedding = self._embedder.embed([query])[0]
        with unit_of_work(self._factory, workspace_id=workspace_id) as session:
            return self._knowledge.search(session, workspace_id, query, embedding, limit)


class RetentionService:
    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory
        self._retention = RetentionRepository()
        self._workspaces = WorkspaceRepository()

    def expire_payloads(self, now: datetime | None = None) -> int:
        current = now or datetime.now(UTC)
        removed = 0
        with unit_of_work(self._factory, operator=True) as session:
            workspaces = self._workspaces.list_all(session)
        for workspace in workspaces:
            with unit_of_work(self._factory, workspace_id=workspace.id) as session:
                removed += self._retention.expire_payloads(
                    session, workspace.id, workspace.payload_retention_days, current
                )
                from engineering_agent.persistence.repositories.monitoring import MonitorRepository

                removed += MonitorRepository().expire_findings(
                    session, workspace.id, current - timedelta(days=workspace.payload_retention_days)
                )
        return removed

    def purge_audit(self, now: datetime | None = None, keep_days: int = 365) -> int:
        current = now or datetime.now(UTC)
        with unit_of_work(self._factory, operator=True) as session:
            return self._retention.purge_audit(session, current - timedelta(days=keep_days))


def require_workspace(view: WorkspaceView | None) -> WorkspaceView:
    if view is None:
        raise WorkspaceNotFound("missing workspace")
    return view
