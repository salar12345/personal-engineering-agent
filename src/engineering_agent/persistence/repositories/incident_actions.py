"""Hand-off, investigation and resolve runs of one incident. Callers open the unit of work."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.orm import Session

from engineering_agent.persistence.session import bind_scope

_COLUMNS = (
    "id, incident_id, kind, status, summary, result, link, branch, commit_sha, "
    "created_at, finished_at"
)


class IncidentActionRepository:
    def start(
        self,
        session: Session,
        workspace_id: UUID,
        incident_id: UUID,
        *,
        kind: str,
        summary: str,
    ) -> UUID | None:
        """Insert a running action, or return None when one of this kind is already running."""
        bind_scope(session, workspace_id=workspace_id)
        session.execute(
            text("SELECT id FROM incidents WHERE id = :incident_id FOR UPDATE"),
            {"incident_id": incident_id},
        )
        running = session.execute(
            text(
                """
                SELECT 1 FROM incident_actions
                WHERE workspace_id = :workspace_id AND incident_id = :incident_id
                  AND kind = :kind AND status = 'running'
                """
            ),
            {"workspace_id": workspace_id, "incident_id": incident_id, "kind": kind},
        ).first()
        if running is not None:
            return None
        action_id = uuid4()
        session.execute(
            text(
                """
                INSERT INTO incident_actions (id, workspace_id, incident_id, kind, status, summary)
                VALUES (:id, :workspace_id, :incident_id, :kind, 'running', :summary)
                """
            ),
            {
                "id": action_id,
                "workspace_id": workspace_id,
                "incident_id": incident_id,
                "kind": kind,
                "summary": summary[:500],
            },
        )
        return action_id

    def finish(
        self,
        session: Session,
        workspace_id: UUID,
        action_id: UUID,
        *,
        status: str,
        summary: str,
        result: str,
        finished_at: datetime,
        link: str = "",
        branch: str = "",
        commit_sha: str = "",
    ) -> None:
        bind_scope(session, workspace_id=workspace_id)
        session.execute(
            text(
                """
                UPDATE incident_actions
                SET status = :status, summary = :summary, result = :result, link = :link,
                    branch = :branch, commit_sha = :commit_sha, finished_at = :finished_at
                WHERE workspace_id = :workspace_id AND id = :id
                """
            ),
            {
                "workspace_id": workspace_id,
                "id": action_id,
                "status": status,
                "summary": summary[:500],
                "result": result[:60_000],
                "link": link[:500],
                "branch": branch[:200],
                "commit_sha": commit_sha[:64],
                "finished_at": finished_at,
            },
        )

    def list_for(
        self, session: Session, workspace_id: UUID, incident_id: UUID
    ) -> list[dict[str, Any]]:
        bind_scope(session, workspace_id=workspace_id)
        rows = session.execute(
            text(
                f"""
                SELECT {_COLUMNS} FROM incident_actions
                WHERE workspace_id = :workspace_id AND incident_id = :incident_id
                ORDER BY created_at DESC
                LIMIT 30
                """
            ),
            {"workspace_id": workspace_id, "incident_id": incident_id},
        ).mappings()
        return [dict(row) for row in rows]

    def list_recent(self, session: Session, workspace_id: UUID, limit: int = 300) -> list[dict[str, Any]]:
        bind_scope(session, workspace_id=workspace_id)
        rows = session.execute(
            text(
                f"""
                SELECT {_COLUMNS} FROM incident_actions
                WHERE workspace_id = :workspace_id
                ORDER BY created_at DESC
                LIMIT :limit
                """
            ),
            {"workspace_id": workspace_id, "limit": limit},
        ).mappings()
        return [dict(row) for row in rows]

    def get(self, session: Session, workspace_id: UUID, action_id: UUID) -> dict[str, Any] | None:
        bind_scope(session, workspace_id=workspace_id)
        row = (
            session.execute(
                text(
                    f"""
                    SELECT {_COLUMNS} FROM incident_actions
                    WHERE workspace_id = :workspace_id AND id = :id
                    """
                ),
                {"workspace_id": workspace_id, "id": action_id},
            )
            .mappings()
            .first()
        )
        return dict(row) if row is not None else None

    def interrupt_running(self, session: Session, workspace_id: UUID, now: datetime) -> int:
        """A run cannot survive a server restart; mark it failed so it can be started again."""
        bind_scope(session, workspace_id=workspace_id)
        result = session.execute(
            text(
                """
                UPDATE incident_actions
                SET status = 'failed', finished_at = :now,
                    summary = 'Stopped because the agent server restarted. Start it again.'
                WHERE workspace_id = :workspace_id AND status = 'running'
                """
            ),
            {"workspace_id": workspace_id, "now": now},
        )
        return int(getattr(result, "rowcount", 0) or 0)
