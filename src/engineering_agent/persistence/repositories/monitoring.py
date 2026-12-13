"""Monitoring rows. Callers open a unit of work so the workspace scope is set."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, cast
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from engineering_agent.domain.enums import Severity
from engineering_agent.domain.monitoring import ScheduleView
from engineering_agent.persistence.session import bind_scope


def _json_list(value: object) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, str) and value:
        loaded = json.loads(value)
        if isinstance(loaded, list):
            return loaded
    return []


def _json_dict(value: object) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value:
        loaded = json.loads(value)
        if isinstance(loaded, dict):
            return loaded
    return {}


def _schedule(row: Any) -> ScheduleView:
    thresholds = {
        str(key): float(item)
        for key, item in _json_dict(row["thresholds"]).items()
        if isinstance(item, (int, float))
    }
    projects = [str(item) for item in _json_list(row["sentry_projects"])]
    services = [item for item in _json_list(row["services"]) if isinstance(item, dict)]
    return ScheduleView(
        enabled=bool(row["enabled"]),
        interval_seconds=int(row["interval_seconds"]),
        timezone=str(row["timezone"]),
        grafana_enabled=bool(row["grafana_enabled"]),
        graylog_enabled=bool(row["graylog_enabled"]),
        sentry_enabled=bool(row["sentry_enabled"]),
        notify_summary=bool(row["notify_summary"]),
        notify_min_severity=Severity(str(row["notify_min_severity"])),
        services=services,
        sentry_projects=projects,
        sentry_project_cap=int(row["sentry_project_cap"]),
        thresholds=thresholds,
        next_due_at=row["next_due_at"],
    )


class MonitorRepository:
    def ensure_schedule(self, session: Session, workspace_id: UUID, now: datetime) -> ScheduleView:
        bind_scope(session, workspace_id=workspace_id)
        session.execute(
            text(
                """
                INSERT INTO monitoring_schedules (workspace_id, next_due_at)
                VALUES (:workspace_id, :now)
                ON CONFLICT (workspace_id) DO NOTHING
                """
            ),
            {"workspace_id": workspace_id, "now": now},
        )
        return self.schedule(session, workspace_id)

    def schedule(self, session: Session, workspace_id: UUID) -> ScheduleView:
        bind_scope(session, workspace_id=workspace_id)
        row = (
            session.execute(
                text("SELECT * FROM monitoring_schedules WHERE workspace_id = :workspace_id"),
                {"workspace_id": workspace_id},
            )
            .mappings()
            .one()
        )
        return _schedule(row)

    def save_schedule(self, session: Session, workspace_id: UUID, view: ScheduleView) -> None:
        bind_scope(session, workspace_id=workspace_id)
        session.execute(
            text(
                """
                UPDATE monitoring_schedules
                SET enabled = :enabled,
                    interval_seconds = :interval_seconds,
                    timezone = :timezone,
                    grafana_enabled = :grafana_enabled,
                    graylog_enabled = :graylog_enabled,
                    sentry_enabled = :sentry_enabled,
                    notify_summary = :notify_summary,
                    notify_min_severity = :notify_min_severity,
                    services = CAST(:services AS jsonb),
                    sentry_projects = CAST(:sentry_projects AS jsonb),
                    sentry_project_cap = :sentry_project_cap,
                    thresholds = CAST(:thresholds AS jsonb)
                WHERE workspace_id = :workspace_id
                """
            ),
            {
                "workspace_id": workspace_id,
                "enabled": view.enabled,
                "interval_seconds": view.interval_seconds,
                "timezone": view.timezone,
                "grafana_enabled": view.grafana_enabled,
                "graylog_enabled": view.graylog_enabled,
                "sentry_enabled": view.sentry_enabled,
                "notify_summary": view.notify_summary,
                "notify_min_severity": view.notify_min_severity.value,
                "services": json.dumps(view.services),
                "sentry_projects": json.dumps(view.sentry_projects),
                "sentry_project_cap": view.sentry_project_cap,
                "thresholds": json.dumps(view.thresholds),
            },
        )

    def set_next_due(self, session: Session, workspace_id: UUID, when: datetime) -> None:
        bind_scope(session, workspace_id=workspace_id)
        session.execute(
            text(
                """
                UPDATE monitoring_schedules SET next_due_at = :when
                WHERE workspace_id = :workspace_id
                """
            ),
            {"workspace_id": workspace_id, "when": when},
        )

    def enqueue(
        self, session: Session, workspace_id: UUID, slot: datetime, available_at: datetime
    ) -> UUID | None:
        bind_scope(session, workspace_id=workspace_id)
        run_id = uuid4()
        inserted = session.execute(
            text(
                """
                INSERT INTO monitoring_runs (id, workspace_id, slot, status, available_at)
                VALUES (:id, :workspace_id, :slot, 'queued', :available_at)
                ON CONFLICT (workspace_id, slot) DO NOTHING
                RETURNING id
                """
            ),
            {
                "id": run_id,
                "workspace_id": workspace_id,
                "slot": slot,
                "available_at": available_at,
            },
        ).scalar_one_or_none()
        if inserted is None:
            return None
        return UUID(str(inserted))

    def claim(self, session: Session) -> UUID | None:
        bind_scope(session, operator=True)
        value = session.execute(text("SELECT claim_next_monitor()")).scalar_one()
        if value is None:
            return None
        return UUID(str(value))

    def reclaim(self, session: Session, cutoff: datetime) -> int:
        bind_scope(session, operator=True)
        value = session.execute(
            text("SELECT reclaim_stale_monitors(:cutoff)"), {"cutoff": cutoff}
        ).scalar_one()
        return int(value or 0)

    def run_workspace(self, session: Session, run_id: UUID) -> UUID | None:
        bind_scope(session, operator=True)
        value = session.execute(
            text("SELECT monitor_workspace(:run)"), {"run": run_id}
        ).scalar_one_or_none()
        if value is None:
            return None
        return UUID(str(value))

    def lock_run(self, session: Session, workspace_id: UUID, run_id: UUID) -> bool:
        bind_scope(session, workspace_id=workspace_id)
        locked = session.execute(
            text(
                """
                UPDATE monitoring_runs
                SET status = 'locked', locked_at = now(), attempts = attempts + 1,
                    started_at = COALESCE(started_at, now())
                WHERE id = :run_id AND workspace_id = :workspace_id AND status = 'queued'
                RETURNING id
                """
            ),
            {"run_id": run_id, "workspace_id": workspace_id},
        ).scalar_one_or_none()
        return locked is not None

    def finish_run(
        self,
        session: Session,
        workspace_id: UUID,
        run_id: UUID,
        *,
        status: str,
        summary: str,
        grafana_error: str,
        graylog_error: str,
        sentry_error: str,
        available_at: datetime | None = None,
    ) -> None:
        bind_scope(session, workspace_id=workspace_id)
        session.execute(
            text(
                """
                UPDATE monitoring_runs
                SET status = :status, summary = :summary, finished_at = now(), locked_at = NULL,
                    grafana_error = :grafana_error, graylog_error = :graylog_error,
                    sentry_error = :sentry_error,
                    available_at = COALESCE(:available_at, available_at)
                WHERE id = :run_id AND workspace_id = :workspace_id
                """
            ),
            {
                "status": status,
                "summary": summary[:2000],
                "grafana_error": grafana_error[:200],
                "graylog_error": graylog_error[:200],
                "sentry_error": sentry_error[:200],
                "available_at": available_at,
                "run_id": run_id,
                "workspace_id": workspace_id,
            },
        )

    def attempts(self, session: Session, workspace_id: UUID, run_id: UUID) -> int:
        bind_scope(session, workspace_id=workspace_id)
        value = session.execute(
            text(
                """
                SELECT attempts FROM monitoring_runs
                WHERE id = :run_id AND workspace_id = :workspace_id
                """
            ),
            {"run_id": run_id, "workspace_id": workspace_id},
        ).scalar_one()
        return int(value)

    def previous_findings(self, session: Session, workspace_id: UUID) -> list[dict[str, Any]]:
        bind_scope(session, workspace_id=workspace_id)
        rows = (
            session.execute(
                text(
                    """
                    SELECT source, service, signature, current_count, detail
                    FROM monitoring_findings
                    WHERE run_id = (
                      SELECT id FROM monitoring_runs
                      WHERE workspace_id = :workspace_id AND status = 'done'
                      ORDER BY finished_at DESC NULLS LAST
                      LIMIT 1
                    )
                    """
                ),
                {"workspace_id": workspace_id},
            )
            .mappings()
            .all()
        )
        return [dict(row) for row in rows]

    def recent_graylog_findings(
        self, session: Session, workspace_id: UUID, since: datetime
    ) -> list[dict[str, Any]]:
        """Graylog findings from earlier checks, used only to word reports."""
        bind_scope(session, workspace_id=workspace_id)
        rows = (
            session.execute(
                text(
                    """
                    SELECT source, service, detail, created_at
                    FROM monitoring_findings
                    WHERE workspace_id = :workspace_id AND source = 'graylog'
                      AND created_at >= :since AND detail <> ''
                    ORDER BY created_at DESC
                    LIMIT 2000
                    """
                ),
                {"workspace_id": workspace_id, "since": since},
            )
            .mappings()
            .all()
        )
        return [dict(row) for row in rows]

    def add_finding(
        self,
        session: Session,
        workspace_id: UUID,
        run_id: UUID,
        *,
        source: str,
        service: str,
        signature: str,
        severity: str,
        summary: str,
        detail: str,
        current_count: int,
        previous_count: int,
    ) -> UUID:
        bind_scope(session, workspace_id=workspace_id)
        finding_id = uuid4()
        session.execute(
            text(
                """
                INSERT INTO monitoring_findings (
                  id, workspace_id, run_id, source, service, signature, severity,
                  summary, detail, current_count, previous_count
                )
                VALUES (
                  :id, :workspace_id, :run_id, :source, :service, :signature, :severity,
                  :summary, :detail, :current_count, :previous_count
                )
                """
            ),
            {
                "id": finding_id,
                "workspace_id": workspace_id,
                "run_id": run_id,
                "source": source,
                "service": service,
                "signature": signature,
                "severity": severity,
                "summary": summary[:1000],
                "detail": detail[:1000],
                "current_count": current_count,
                "previous_count": previous_count,
            },
        )
        return finding_id

    def known_incidents(
        self, session: Session, workspace_id: UUID, since: datetime
    ) -> list[dict[str, Any]]:
        bind_scope(session, workspace_id=workspace_id)
        rows = (
            session.execute(
                text(
                    """
                    SELECT id, fingerprint, status, severity, service, title, description,
                           last_detected_at, resolved_at, first_detected_at, hypothesis, actions
                    FROM incidents
                    WHERE workspace_id = :workspace_id
                      AND (status <> 'resolved' OR resolved_at >= :since)
                    """
                ),
                {"workspace_id": workspace_id, "since": since},
            )
            .mappings()
            .all()
        )
        return [dict(row) for row in rows]

    def insert_incident(self, session: Session, workspace_id: UUID, row: dict[str, Any]) -> UUID:
        bind_scope(session, workspace_id=workspace_id)
        incident_id = uuid4()
        session.execute(
            text(
                """
                INSERT INTO incidents (
                  id, workspace_id, fingerprint, service, severity, title, description, status,
                  first_detected_at, last_detected_at, hypothesis, actions
                )
                VALUES (
                  :id, :workspace_id, :fingerprint, :service, :severity, :title, :description, :status,
                  :now, :now, :hypothesis, CAST(:actions AS jsonb)
                )
                """
            ),
            {"id": incident_id, "workspace_id": workspace_id, "now": row["now"], **row},
        )
        return incident_id

    def update_incident(self, session: Session, workspace_id: UUID, row: dict[str, Any]) -> None:
        bind_scope(session, workspace_id=workspace_id)
        session.execute(
            text(
                """
                UPDATE incidents
                SET status = :status, severity = :severity, title = :title, service = :service,
                    last_detected_at = :now, resolved_at = :resolved_at,
                    hypothesis = :hypothesis, actions = CAST(:actions AS jsonb),
                    description = :description
                WHERE id = :id AND workspace_id = :workspace_id
                """
            ),
            {"workspace_id": workspace_id, **row},
        )

    def add_event(
        self,
        session: Session,
        workspace_id: UUID,
        incident_id: UUID,
        *,
        status: str,
        severity: str,
        note: str,
    ) -> None:
        bind_scope(session, workspace_id=workspace_id)
        session.execute(
            text(
                """
                INSERT INTO incident_events (id, workspace_id, incident_id, status, severity, note)
                VALUES (:id, :workspace_id, :incident_id, :status, :severity, :note)
                """
            ),
            {
                "id": uuid4(),
                "workspace_id": workspace_id,
                "incident_id": incident_id,
                "status": status,
                "severity": severity,
                "note": note[:500],
            },
        )

    def add_evidence(
        self, session: Session, workspace_id: UUID, incident_id: UUID, finding_id: UUID
    ) -> None:
        bind_scope(session, workspace_id=workspace_id)
        session.execute(
            text(
                """
                INSERT INTO incident_evidence (workspace_id, incident_id, finding_id)
                VALUES (:workspace_id, :incident_id, :finding_id)
                ON CONFLICT DO NOTHING
                """
            ),
            {
                "workspace_id": workspace_id,
                "incident_id": incident_id,
                "finding_id": finding_id,
            },
        )

    def add_report(
        self,
        session: Session,
        workspace_id: UUID,
        *,
        run_id: UUID | None,
        incident_id: UUID | None,
        body: str,
    ) -> UUID:
        bind_scope(session, workspace_id=workspace_id)
        report_id = uuid4()
        session.execute(
            text(
                """
                INSERT INTO monitoring_reports (id, workspace_id, run_id, incident_id, body)
                VALUES (:id, :workspace_id, :run_id, :incident_id, :body)
                """
            ),
            {
                "id": report_id,
                "workspace_id": workspace_id,
                "run_id": run_id,
                "incident_id": incident_id,
                "body": body,
            },
        )
        return report_id

    def notify(
        self,
        session: Session,
        workspace_id: UUID,
        incident_id: UUID,
        *,
        reason: str,
        channel: str = "local",
    ) -> bool:
        bind_scope(session, workspace_id=workspace_id)
        inserted = session.execute(
            text(
                """
                INSERT INTO notification_history (id, workspace_id, incident_id, reason, channel)
                VALUES (:id, :workspace_id, :incident_id, :reason, :channel)
                ON CONFLICT (incident_id, reason, channel) DO NOTHING
                RETURNING id
                """
            ),
            {
                "id": uuid4(),
                "workspace_id": workspace_id,
                "incident_id": incident_id,
                "reason": reason,
                "channel": channel,
            },
        ).scalar_one_or_none()
        return inserted is not None

    def list_runs(
        self, session: Session, workspace_id: UUID, limit: int = 20
    ) -> list[dict[str, Any]]:
        bind_scope(session, workspace_id=workspace_id)
        rows = (
            session.execute(
                text(
                    """
                    SELECT id, slot, status, attempts, summary, grafana_error, graylog_error,
                           sentry_error, started_at, finished_at
                    FROM monitoring_runs
                    WHERE workspace_id = :workspace_id
                    ORDER BY slot DESC
                    LIMIT :limit
                    """
                ),
                {"workspace_id": workspace_id, "limit": limit},
            )
            .mappings()
            .all()
        )
        return [dict(row) for row in rows]

    def list_incidents(
        self, session: Session, workspace_id: UUID, limit: int = 50
    ) -> list[dict[str, Any]]:
        bind_scope(session, workspace_id=workspace_id)
        rows = (
            session.execute(
                text(
                    """
                    SELECT id, fingerprint, service, severity, title, description, status,
                           first_detected_at, last_detected_at, hypothesis, task_status, assignee, task_ref, task_note, handed_off_at
                    FROM incidents
                    WHERE workspace_id = :workspace_id
                    ORDER BY last_detected_at DESC
                    LIMIT :limit
                    """
                ),
                {"workspace_id": workspace_id, "limit": limit},
            )
            .mappings()
            .all()
        )
        return [dict(row) for row in rows]

    def list_reports(
        self,
        session: Session,
        workspace_id: UUID,
        *,
        service: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        bind_scope(session, workspace_id=workspace_id)
        rows = (
            session.execute(
                text(
                    """
                    SELECT r.id, r.run_id, r.incident_id, r.body, r.created_at,
                           COALESCE(i.service, '') AS service,
                           COALESCE(i.severity, '') AS severity,
                           COALESCE(i.status, '') AS status,
                           COALESCE(i.title, 'Monitoring summary') AS title,
                           COALESCE(i.task_status, '') AS task_status,
                           COALESCE(i.assignee, '') AS assignee,
                           COALESCE(i.task_ref, '') AS task_ref
                    FROM monitoring_reports r
                    LEFT JOIN incidents i ON i.id = r.incident_id
                    WHERE r.workspace_id = :workspace_id
                      AND (CAST(:service AS text) IS NULL OR COALESCE(i.service, '') = :service)
                    ORDER BY r.created_at DESC
                    LIMIT :limit
                    """
                ),
                {"workspace_id": workspace_id, "service": service, "limit": limit},
            )
            .mappings()
            .all()
        )
        return [dict(row) for row in rows]

    def incident_detail(
        self, session: Session, workspace_id: UUID, incident_id: UUID
    ) -> dict[str, Any] | None:
        bind_scope(session, workspace_id=workspace_id)
        row = (
            session.execute(
                text(
                    """
                    SELECT id, fingerprint, service, severity, title, description, status,
                           first_detected_at, last_detected_at, resolved_at, hypothesis, actions, task_status, assignee, task_ref, task_note, handed_off_at
                    FROM incidents
                    WHERE workspace_id = :workspace_id AND id = :incident_id
                    """
                ),
                {"workspace_id": workspace_id, "incident_id": incident_id},
            )
            .mappings()
            .first()
        )
        if row is None:
            return None
        findings = (
            session.execute(
                text(
                    """
                    SELECT source, service, signature, severity, summary, current_count, previous_count
                    FROM monitoring_findings
                    WHERE id IN (
                      SELECT finding_id FROM incident_evidence WHERE incident_id = :incident_id
                    )
                    """
                ),
                {"incident_id": incident_id},
            )
            .mappings()
            .all()
        )
        report = session.execute(
            text(
                """
                SELECT body FROM monitoring_reports
                WHERE incident_id = :incident_id
                ORDER BY created_at DESC
                LIMIT 1
                """
            ),
            {"incident_id": incident_id},
        ).scalar_one_or_none()
        detail = dict(row)
        detail["findings"] = [dict(item) for item in findings]
        detail["report"] = str(report or "")
        return detail

    def run_for_slot(self, session: Session, workspace_id: UUID, slot: datetime) -> UUID | None:
        bind_scope(session, workspace_id=workspace_id)
        value = session.execute(
            text(
                """
                SELECT id FROM monitoring_runs
                WHERE workspace_id = :workspace_id AND slot = :slot
                """
            ),
            {"workspace_id": workspace_id, "slot": slot},
        ).scalar_one_or_none()
        if value is None:
            return None
        return UUID(str(value))

    def set_task(
        self,
        session: Session,
        workspace_id: UUID,
        incident_id: UUID,
        *,
        task_status: str,
        assignee: str,
        task_ref: str,
        task_note: str,
        handed_off_at: datetime | None,
    ) -> bool:
        bind_scope(session, workspace_id=workspace_id)
        result = session.execute(
            text(
                """
                UPDATE incidents
                SET task_status = :task_status, assignee = :assignee, task_ref = :task_ref,
                    task_note = :task_note, handed_off_at = :handed_off_at
                WHERE workspace_id = :workspace_id AND id = :incident_id
                """
            ),
            {
                "workspace_id": workspace_id,
                "incident_id": incident_id,
                "task_status": task_status,
                "assignee": assignee,
                "task_ref": task_ref,
                "task_note": task_note,
                "handed_off_at": handed_off_at,
            },
        )
        return bool(getattr(result, "rowcount", 0))

    def set_status(
        self,
        session: Session,
        workspace_id: UUID,
        incident_id: UUID,
        *,
        status: str,
        resolved_at: datetime | None,
    ) -> bool:
        bind_scope(session, workspace_id=workspace_id)
        updated = session.execute(
            text(
                """
                UPDATE incidents
                SET status = :status, resolved_at = :resolved_at, last_detected_at = now()
                WHERE id = :incident_id AND workspace_id = :workspace_id
                RETURNING id
                """
            ),
            {
                "status": status,
                "resolved_at": resolved_at,
                "incident_id": incident_id,
                "workspace_id": workspace_id,
            },
        ).scalar_one_or_none()
        return updated is not None

    def expire_findings(self, session: Session, workspace_id: UUID, cutoff: datetime) -> int:
        bind_scope(session, workspace_id=workspace_id)
        result = session.execute(
            text(
                """
                UPDATE monitoring_findings
                SET summary = '[expired]', detail = ''
                WHERE workspace_id = :workspace_id
                  AND created_at < :cutoff
                  AND summary <> '[expired]'
                """
            ),
            {"workspace_id": workspace_id, "cutoff": cutoff},
        )
        return int(cast(CursorResult[Any], result).rowcount or 0)
