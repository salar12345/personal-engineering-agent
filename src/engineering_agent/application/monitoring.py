"""Collect observability signals and turn them into one incident per fingerprint."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from engineering_agent.core.errors import EngineeringAgentError
from engineering_agent.core.redaction import redact_text
from engineering_agent.domain.enums import MetricKind, Severity
from engineering_agent.domain.monitoring import (
    KnownIncident,
    ObservedFinding,
    ScheduleView,
    correlate,
    describe_incident,
    graylog_scopes,
    group_fingerprint,
    incident_summary,
    log_findings,
    metric_finding,
    plan_incident_changes,
    render_report,
    sentry_findings,
    sentry_owners,
)
from engineering_agent.domain.reports import IncidentReport
from engineering_agent.integrations.grafana.port import MetricsSource
from engineering_agent.integrations.graylog.port import LogSource
from engineering_agent.integrations.sentry.port import ErrorTracker
from engineering_agent.persistence.repositories.monitoring import MonitorRepository

LOG_QUERY = 'ERROR OR CRITICAL OR exception OR timeout OR "status:5"'
Analyzer = Callable[[list[ObservedFinding], set[UUID]], IncidentReport | None]


def _mean(samples: list[float]) -> float | None:
    usable = [value for value in samples if value == value]
    if not usable:
        return None
    return sum(usable) / len(usable)


def _services(schedule: ScheduleView) -> list[str]:
    names: list[str] = []
    for item in schedule.services:
        name = str(item.get("name") or "").strip()
        if name:
            names.append(name)
    return names


def _metric_jobs(schedule: ScheduleView) -> list[tuple[str, str, str, str]]:
    jobs: list[tuple[str, str, str, str]] = []
    for item in schedule.services:
        service = str(item.get("name") or "").strip()
        datasource = str(item.get("datasource_uid") or "").strip()
        metrics = item.get("metrics")
        if not service or not datasource or not isinstance(metrics, list):
            continue
        for metric in metrics:
            if not isinstance(metric, dict):
                continue
            kind = str(metric.get("kind") or "")
            name = str(metric.get("metric") or "").strip()
            if kind in {item.value for item in MetricKind} and name:
                jobs.append((service, datasource, kind, name))
    return jobs


def collect_grafana(
    source: MetricsSource | None,
    schedule: ScheduleView,
    start: datetime,
    end: datetime,
    previous: dict[str, float],
) -> tuple[list[ObservedFinding], str]:
    if source is None or not schedule.grafana_enabled:
        return [], ""
    findings: list[ObservedFinding] = []
    failures: list[str] = []
    alerts = getattr(source, "alert_states", None)
    if callable(alerts):
        try:
            for name in alerts():
                findings.append(
                    ObservedFinding(
                        source="grafana",
                        signature=f"alert:{name.casefold()}",
                        severity=Severity.high,
                        summary=f"Grafana alert {name} is firing.",
                        current_count=1,
                    )
                )
        except EngineeringAgentError as exc:
            failures.append(type(exc).__name__)
    for service, datasource, kind, metric in _metric_jobs(schedule):
        try:
            series = source.query(
                datasource_uid=datasource,
                kind=MetricKind(kind),
                metric=metric,
                service=service,
                start=start,
                end=end,
            )
        except EngineeringAgentError as exc:
            failures.append(type(exc).__name__)
            continue
        signature = f"{kind}:{metric}".casefold()
        found = metric_finding(
            service=service,
            kind=kind,
            metric=metric,
            current=_mean([sample.value for sample in series.samples]),
            previous=previous.get(signature),
            thresholds=schedule.thresholds,
        )
        if found is not None:
            findings.append(found)
    return findings, failures[0] if failures else ""


def collect_graylog(
    source: LogSource | None,
    schedule: ScheduleView,
    start: datetime,
    end: datetime,
    previous: dict[str, int],
) -> tuple[list[ObservedFinding], str]:
    if source is None or not schedule.graylog_enabled:
        return [], ""
    scopes = graylog_scopes(schedule.services)
    if not scopes:
        try:
            patterns = source.patterns(query=LOG_QUERY, start=start, end=end)
        except EngineeringAgentError as exc:
            return [], type(exc).__name__
        pairs = [(pattern.message, pattern.count) for pattern in patterns]
        return log_findings(pairs, previous, _services(schedule), schedule.thresholds), ""
    findings: list[ObservedFinding] = []
    failures: list[str] = []
    for service, streams in scopes:
        try:
            patterns = source.patterns(query=LOG_QUERY, start=start, end=end, streams=streams)
        except EngineeringAgentError as exc:
            failures.append(type(exc).__name__)
            continue
        pairs = [(pattern.message, pattern.count) for pattern in patterns]
        for found in log_findings(pairs, previous, [service], schedule.thresholds):
            findings.append(found.model_copy(update={"service": service}))
    return findings, failures[0] if failures else ""


def collect_sentry(
    source: ErrorTracker | None,
    schedule: ScheduleView,
    projects: list[str],
    previous: dict[str, tuple[int, str]],
) -> tuple[list[ObservedFinding], str]:
    if source is None or not schedule.sentry_enabled:
        return [], ""
    cap = max(1, schedule.sentry_project_cap)
    chosen = projects[:cap]
    owner = sentry_owners(schedule.services)
    findings: list[ObservedFinding] = []
    failures: list[str] = []
    queries = (
        ("new", "is:unresolved firstSeen:-1h"),
        ("regressed", "is:regressed"),
        ("unresolved", "is:unresolved lastSeen:-1h"),
    )
    regressed_supported = True
    for project in chosen:
        for kind, query in queries:
            if kind == "regressed" and not regressed_supported:
                continue
            try:
                issues = source.list_issues(project, query)
            except EngineeringAgentError as exc:
                if kind == "regressed" and "HTTP 400" in str(exc):
                    # Older self-hosted Sentry has no is:regressed search.
                    regressed_supported = False
                    continue
                failures.append(type(exc).__name__)
                continue
            service = owner.get(project, project)
            packed = [
                (issue.id, issue.title, issue.count, issue.last_seen, service)
                for issue in issues[:30]
            ]
            findings.extend(
                sentry_findings(packed, previous, kind=kind, thresholds=schedule.thresholds)
            )
    return findings, failures[0] if failures else ""


def _previous(
    rows: list[dict[str, Any]],
) -> tuple[dict[str, float], dict[str, int], dict[str, tuple[int, str]]]:
    metrics: dict[str, float] = {}
    logs: dict[str, int] = {}
    issues: dict[str, tuple[int, str]] = {}
    for row in rows:
        source = str(row.get("source") or "")
        signature = str(row.get("signature") or "")
        count = int(row.get("current_count") or 0)
        if source == "grafana":
            metrics[signature] = count / 1000
        elif source == "graylog":
            logs[signature] = count
        elif source == "sentry":
            issues[signature] = (count, str(row.get("detail") or ""))
    return metrics, logs, issues


def gather(
    schedule: ScheduleView,
    *,
    metrics: MetricsSource | None,
    logs: LogSource | None,
    errors: ErrorTracker | None,
    projects: list[str],
    previous_rows: list[dict[str, Any]],
    now: datetime,
) -> tuple[list[ObservedFinding], str, str, str]:
    metric_prev, log_prev, issue_prev = _previous(previous_rows)
    start = now - timedelta(seconds=schedule.interval_seconds)
    grafana, grafana_error = collect_grafana(metrics, schedule, start, now, metric_prev)
    graylog, graylog_error = collect_graylog(logs, schedule, start, now, log_prev)
    sentry, sentry_error = collect_sentry(errors, schedule, projects, issue_prev)
    return grafana + graylog + sentry, grafana_error, graylog_error, sentry_error


def _status_for(action: str, current: str) -> str:
    if action == "open":
        return "new"
    if action == "reopen":
        return "reopened"
    if action == "resolve":
        return "resolved"
    if current == "new":
        return "ongoing"
    return current or "ongoing"


def record_findings(
    session: Session,
    repository: MonitorRepository,
    workspace_id: UUID,
    run_id: UUID,
    findings: list[ObservedFinding],
) -> dict[str, UUID]:
    stored: dict[str, UUID] = {}
    for finding in findings:
        finding_id = repository.add_finding(
            session,
            workspace_id,
            run_id,
            source=finding.source,
            service=finding.service,
            signature=finding.signature,
            severity=finding.severity.value,
            summary=redact_text(finding.summary),
            detail=redact_text(finding.detail),
            current_count=finding.current_count,
            previous_count=finding.previous_count,
        )
        stored[f"{finding.source}:{finding.signature}"] = finding_id
    return stored


def apply_incidents(
    session: Session,
    repository: MonitorRepository,
    *,
    workspace_id: UUID,
    workspace_name: str,
    run_id: UUID,
    schedule: ScheduleView,
    findings: list[ObservedFinding],
    finding_ids: dict[str, UUID],
    now: datetime,
    analyze: Analyzer | None,
    previous_rows: list[dict[str, Any]] | None = None,
    history_rows: list[dict[str, Any]] | None = None,
) -> str:
    """previous_rows and history_rows only shape the wording of descriptions and reports.

    They never change detection, severity, or the incident lifecycle.
    """
    since = now - timedelta(seconds=86400)
    known_rows = repository.known_incidents(session, workspace_id, since)
    known = [
        KnownIncident(
            fingerprint=str(row["fingerprint"]),
            status=str(row["status"]),
            severity=Severity(str(row["severity"])),
            last_detected_at=row["last_detected_at"],
            resolved_at=row["resolved_at"],
        )
        for row in known_rows
    ]
    by_fingerprint = {str(row["fingerprint"]): row for row in known_rows}
    groups = correlate(findings)
    changes = plan_incident_changes(
        groups,
        known,
        now=now,
        interval_seconds=schedule.interval_seconds,
        minimum=schedule.notify_min_severity,
    )
    group_by_fingerprint = {group_fingerprint(group): group for group in groups}
    summaries: list[str] = []
    for change in changes:
        group = group_by_fingerprint.get(change.fingerprint, [])
        existing = by_fingerprint.get(change.fingerprint)
        status = _status_for(change.action.value, str(existing["status"]) if existing else "")
        hypothesis = "Not enough evidence for a root cause."
        actions = ["Review the stored findings before changing production."]
        confidence = "Low"
        evidence_ids = [
            finding_ids[f"{item.source}:{item.signature}"]
            for item in group
            if f"{item.source}:{item.signature}" in finding_ids
        ]
        if (
            analyze is not None
            and change.action.value in {"open", "reopen", "escalate"}
            and evidence_ids
        ):
            report = analyze(group, set(evidence_ids))
            if report is not None:
                hypothesis = report.hypotheses[0].statement if report.hypotheses else hypothesis
                actions = report.next_steps or actions
                confidence = (
                    report.hypotheses[0].confidence.value if report.hypotheses else "Medium"
                )
        resolved_at = now if status == "resolved" else None
        description = (
            redact_text(describe_incident(group, change.service, previous_rows, history_rows))
            if group
            else ""
        )
        if not description:
            description = (
                str(existing["description"] or existing["title"]) if existing else change.title
            )
        if existing is None or (
            str(existing["status"]) == "resolved" and change.action.value == "open"
        ):
            incident_id = repository.insert_incident(
                session,
                workspace_id,
                {
                    "fingerprint": change.fingerprint,
                    "service": change.service,
                    "severity": change.severity.value,
                    "title": redact_text(change.title or description.split("\n", 1)[0]),
                    "description": description,
                    "status": status,
                    "now": now,
                    "hypothesis": hypothesis,
                    "actions": json.dumps(actions),
                },
            )
        else:
            incident_id = UUID(str(existing["id"]))
            repository.update_incident(
                session,
                workspace_id,
                {
                    "id": incident_id,
                    "status": status,
                    "severity": change.severity.value,
                    "title": redact_text(change.title) or str(existing["title"]),
                    "service": change.service or str(existing["service"]),
                    "now": now,
                    "resolved_at": resolved_at,
                    "hypothesis": hypothesis
                    if change.action.value != "resolve"
                    else str(existing["hypothesis"]),
                    "actions": json.dumps(actions),
                    "description": description or str(existing["title"]),
                },
            )
        repository.add_event(
            session,
            workspace_id,
            incident_id,
            status=status,
            severity=change.severity.value,
            note=change.action.value,
        )
        for finding_id in evidence_ids:
            repository.add_evidence(session, workspace_id, incident_id, finding_id)
        first = existing["first_detected_at"] if existing else now
        body = render_report(
            workspace=workspace_name,
            service=change.service,
            incident_id=str(incident_id),
            severity=change.severity.value,
            status=status,
            first_detected=str(first),
            last_updated=now.isoformat(),
            summary=(
                incident_summary(group, change.service, previous_rows, history_rows)
                if group
                else change.title or "Incident updated."
            ),
            findings=group,
            hypothesis=hypothesis,
            actions=actions,
            confidence=confidence,
            previous_rows=previous_rows,
            history_rows=history_rows,
        )
        if change.action.value != "update":
            repository.add_report(
                session,
                workspace_id,
                run_id=run_id,
                incident_id=incident_id,
                body=redact_text(body),
            )
        if change.notify:
            reason = change.action.value
            if change.action.value == "escalate":
                reason = f"escalate:{change.severity.value}"
            repository.notify(session, workspace_id, incident_id, reason=reason)
        summaries.append(f"{change.action.value} {change.fingerprint}")
    if schedule.notify_summary and not summaries:
        repository.add_report(
            session,
            workspace_id,
            run_id=run_id,
            incident_id=None,
            body=(
                "# Monitoring summary\n\nNo new or changed incident in this interval.\n"
                + (
                    "\nNo new Graylog error patterns were detected.\n"
                    if schedule.graylog_enabled
                    and not any(item.source == "graylog" for item in findings)
                    else ""
                )
            ),
        )
    if not summaries:
        return "No incident change."
    return "; ".join(summaries[:12])


def _stamp(value: object) -> str:
    if value is None:
        return ""
    return str(value)


class MonitorService:
    """Schedule and history for the active workspace. Collection stays outside this class."""

    def __init__(
        self,
        factory: Any,
        active: Callable[[], Any],
        execute: Callable[[UUID, UUID], None],
        monitored: Callable[[UUID], list[str]] | None = None,
    ) -> None:
        self._factory = factory
        self._active = active
        self._execute = execute
        self._monitored = monitored
        self._repository = MonitorRepository()

    def get_schedule(self) -> dict[str, object]:
        workspace = self._active()
        from engineering_agent.persistence.session import unit_of_work

        with unit_of_work(self._factory, workspace_id=workspace.id) as session:
            schedule = self._repository.ensure_schedule(session, workspace.id, datetime.now(UTC))
        shown = _schedule_dict(schedule)
        shown["monitored_services"] = self._monitored(workspace.id) if self._monitored else []
        return shown

    def put_schedule(self, payload: dict[str, object]) -> dict[str, object]:
        from engineering_agent.core.errors import InvalidRequest
        from engineering_agent.domain.monitoring import clamp_interval, valid_timezone
        from engineering_agent.persistence.session import unit_of_work

        timezone_name = str(payload.get("timezone") or "UTC")
        if not valid_timezone(timezone_name):
            raise InvalidRequest("timezone is not recognized")
        try:
            minimum = Severity(str(payload.get("notify_min_severity") or "medium"))
        except ValueError as exc:
            raise InvalidRequest("severity is not recognized") from exc
        workspace = self._active()
        with unit_of_work(self._factory, workspace_id=workspace.id) as session:
            current = self._repository.ensure_schedule(session, workspace.id, datetime.now(UTC))
            current.enabled = bool(payload.get("enabled", current.enabled))
            interval = payload.get("interval_seconds")
            current.interval_seconds = clamp_interval(
                interval if isinstance(interval, int) else current.interval_seconds
            )
            current.timezone = timezone_name
            current.grafana_enabled = bool(payload.get("grafana_enabled", current.grafana_enabled))
            current.graylog_enabled = bool(payload.get("graylog_enabled", current.graylog_enabled))
            current.sentry_enabled = bool(payload.get("sentry_enabled", current.sentry_enabled))
            current.notify_summary = bool(payload.get("notify_summary", current.notify_summary))
            current.notify_min_severity = minimum
            services = payload.get("services")
            if isinstance(services, list):
                current.services = [item for item in services if isinstance(item, dict)]
            projects = payload.get("sentry_projects")
            if isinstance(projects, list):
                current.sentry_projects = [str(item) for item in projects]
            thresholds = payload.get("thresholds")
            if isinstance(thresholds, dict):
                current.thresholds = {
                    str(key): float(value)
                    for key, value in thresholds.items()
                    if isinstance(value, (int, float))
                }
            cap = payload.get("sentry_project_cap")
            if isinstance(cap, int):
                current.sentry_project_cap = max(1, min(cap, 50))
            self._repository.save_schedule(session, workspace.id, current)
            saved = self._repository.schedule(session, workspace.id)
        return _schedule_dict(saved)

    def run(self) -> dict[str, object]:
        from engineering_agent.persistence.session import unit_of_work

        workspace = self._active()
        slot = datetime.now(UTC).replace(microsecond=0)
        with unit_of_work(self._factory, workspace_id=workspace.id) as session:
            self._repository.ensure_schedule(session, workspace.id, slot)
            run_id = self._repository.enqueue(session, workspace.id, slot, slot)
            if run_id is None:
                existing = self._repository.run_for_slot(session, workspace.id, slot)
                return {"run_id": str(existing or ""), "status": "already-queued"}
            locked = self._repository.lock_run(session, workspace.id, run_id)
        if not locked:
            return {"run_id": str(run_id), "status": "already-running"}
        self._execute(workspace.id, run_id)
        return {"run_id": str(run_id), "status": "done"}

    def runs(self) -> list[dict[str, object]]:
        from engineering_agent.persistence.session import unit_of_work

        workspace = self._active()
        with unit_of_work(self._factory, workspace_id=workspace.id) as session:
            rows = self._repository.list_runs(session, workspace.id)
        return [_public_row(row) for row in rows]

    def incidents(self) -> list[dict[str, object]]:
        from engineering_agent.persistence.session import unit_of_work

        workspace = self._active()
        with unit_of_work(self._factory, workspace_id=workspace.id) as session:
            rows = self._repository.list_incidents(session, workspace.id)
        return [_public_row(row) for row in rows]

    def reports(self, service: str | None = None) -> list[dict[str, object]]:
        from engineering_agent.persistence.session import unit_of_work

        workspace = self._active()
        with unit_of_work(self._factory, workspace_id=workspace.id) as session:
            rows = self._repository.list_reports(session, workspace.id, service=service)
        return [_public_row(row) for row in rows]

    def incident(self, incident_id: str) -> dict[str, object]:
        from engineering_agent.core.errors import NotFound
        from engineering_agent.persistence.session import unit_of_work

        workspace = self._active()
        with unit_of_work(self._factory, workspace_id=workspace.id) as session:
            detail = self._repository.incident_detail(session, workspace.id, UUID(incident_id))
        if detail is None:
            raise NotFound("incident was not found")
        return _public_row(detail)

    def set_task(self, incident_id: str, payload: dict[str, object]) -> dict[str, object]:
        """Record who the incident's task went to. Nothing is sent outside this app."""
        from engineering_agent.core.errors import InvalidRequest, NotFound
        from engineering_agent.domain.monitoring import clean_task
        from engineering_agent.persistence.session import unit_of_work

        cleaned = clean_task(
            str(payload.get("status") or ""),
            str(payload.get("assignee") or ""),
            str(payload.get("ref") or ""),
            str(payload.get("note") or ""),
        )
        if isinstance(cleaned, str):
            raise InvalidRequest(cleaned)
        status, assignee, ref, note = cleaned
        workspace = self._active()
        now = datetime.now(UTC)
        with unit_of_work(self._factory, workspace_id=workspace.id) as session:
            updated = self._repository.set_task(
                session,
                workspace.id,
                UUID(incident_id),
                task_status=status,
                assignee=assignee,
                task_ref=ref,
                task_note=note,
                handed_off_at=now if status == "handed_off" else None,
            )
            if not updated:
                raise NotFound("incident was not found")
            detail = self._repository.incident_detail(session, workspace.id, UUID(incident_id))
            if detail is None:
                raise NotFound("incident was not found")
            label = {"open": "task reopened", "dismissed": "task dismissed"}.get(
                status, f"task handed to {assignee}" + (f" ({ref})" if ref else "")
            )
            self._repository.add_event(
                session,
                workspace.id,
                UUID(incident_id),
                status=str(detail["status"]),
                severity=str(detail["severity"]),
                note=label[:200],
            )
        return _public_row(detail)

    def set_status(self, incident_id: str, status: str) -> dict[str, object]:
        from engineering_agent.core.errors import InvalidRequest, NotFound
        from engineering_agent.persistence.session import unit_of_work

        allowed = {"new", "investigating", "ongoing", "resolved", "reopened"}
        if status not in allowed:
            raise InvalidRequest("status is not recognized")
        workspace = self._active()
        resolved_at = datetime.now(UTC) if status == "resolved" else None
        with unit_of_work(self._factory, workspace_id=workspace.id) as session:
            updated = self._repository.set_status(
                session,
                workspace.id,
                UUID(incident_id),
                status=status,
                resolved_at=resolved_at,
            )
            if not updated:
                raise NotFound("incident was not found")
            detail = self._repository.incident_detail(session, workspace.id, UUID(incident_id))
            if detail is None:
                raise NotFound("incident was not found")
            self._repository.add_event(
                session,
                workspace.id,
                UUID(incident_id),
                status=status,
                severity=str(detail["severity"]),
                note="manual",
            )
        return _public_row(detail)


def _schedule_dict(schedule: ScheduleView) -> dict[str, object]:
    return {
        "enabled": schedule.enabled,
        "interval_seconds": schedule.interval_seconds,
        "timezone": schedule.timezone,
        "grafana_enabled": schedule.grafana_enabled,
        "graylog_enabled": schedule.graylog_enabled,
        "sentry_enabled": schedule.sentry_enabled,
        "notify_summary": schedule.notify_summary,
        "notify_min_severity": schedule.notify_min_severity.value,
        "services": schedule.services,
        "sentry_projects": schedule.sentry_projects,
        "sentry_project_cap": schedule.sentry_project_cap,
        "thresholds": schedule.thresholds,
        "next_due_at": _stamp(schedule.next_due_at),
    }


def _public_row(row: dict[str, Any]) -> dict[str, object]:
    public: dict[str, object] = {}
    for key, value in row.items():
        if isinstance(value, UUID):
            public[key] = str(value)
        elif isinstance(value, datetime):
            public[key] = value.isoformat()
        elif isinstance(value, list):
            public[key] = [_public_row(item) if isinstance(item, dict) else item for item in value]
        else:
            public[key] = value
    return public
