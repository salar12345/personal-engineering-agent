"""Monitoring rules: detection, correlation, dedup, and partial collection."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from fastapi.testclient import TestClient

from engineering_agent.api.app import Runtime, create_app
from engineering_agent.application.monitoring import collect_grafana, collect_sentry
from engineering_agent.core.config import Settings
from engineering_agent.core.errors import IntegrationError
from engineering_agent.domain.enums import MetricKind, Severity
from engineering_agent.domain.monitoring import (
    KnownIncident,
    ObservedFinding,
    ScheduleView,
    correlate,
    group_fingerprint,
    log_findings,
    metric_finding,
    monitoring_slot,
    plan_incident_changes,
    ratio_severity,
    render_report,
    sentry_findings,
)
from engineering_agent.domain.observability import MetricSeries

NOW = datetime(2026, 12, 12, 13, 5, tzinfo=UTC)


def test_slot_aligns_to_the_hour_in_the_workspace_zone() -> None:
    slot = monitoring_slot(NOW, "UTC", 3600)
    assert slot == datetime(2026, 12, 12, 13, 0, tzinfo=UTC)
    again = monitoring_slot(NOW + timedelta(minutes=10), "UTC", 3600)
    assert again == slot


def test_ratio_ignores_small_counts_and_raises_on_a_spike() -> None:
    assert ratio_severity(10, 2, ratio=3, minimum=20) is None
    assert ratio_severity(90, 12, ratio=3, minimum=20) == Severity.high


def test_metric_and_log_and_sentry_rules() -> None:
    latency = metric_finding(
        service="payments",
        kind="latency",
        metric="http_request_duration",
        current=2.5,
        previous=0.2,
        thresholds={"latency_ratio": 2},
    )
    assert latency is not None
    assert latency.severity == Severity.high
    logs = log_findings(
        [("payments database connection timeout", 850)],
        {"payments database connection timeout": 12},
        ["payments"],
        {"ratio": 3, "min_count": 20},
    )
    assert logs[0].service == "payments"
    assert logs[0].current_count == 850
    unchanged = sentry_findings(
        [("1", "timeout", 4, "same", "payments")],
        {"1": (4, "same")},
        kind="unresolved",
        thresholds={"ratio": 3, "min_count": 5},
    )
    assert unchanged == []
    opened = sentry_findings(
        [("2", "new timeout", 3, "now", "payments")],
        {},
        kind="new",
        thresholds={},
    )
    assert opened[0].severity == Severity.high


def test_correlation_dedup_reopen_and_resolve() -> None:
    grafana = ObservedFinding(
        source="grafana",
        service="payments",
        signature="latency:http",
        severity=Severity.high,
        summary="latency increased",
        current_count=2500,
        previous_count=200,
    )
    logs = ObservedFinding(
        source="graylog",
        service="payments",
        signature="database connection timeout",
        severity=Severity.high,
        summary="850 timeouts",
        current_count=850,
        previous_count=12,
    )
    groups = correlate([grafana, logs])
    assert len(groups) == 1
    fingerprint = group_fingerprint(groups[0])
    first = plan_incident_changes(groups, [], now=NOW, interval_seconds=3600, minimum=Severity.medium)
    assert first[0].action.value == "open"
    assert first[0].notify
    known = [
        KnownIncident(
            fingerprint=fingerprint,
            status="ongoing",
            severity=Severity.high,
            last_detected_at=NOW - timedelta(minutes=30),
        )
    ]
    second = plan_incident_changes(
        groups, known, now=NOW, interval_seconds=3600, minimum=Severity.medium
    )
    assert second[0].action.value == "update"
    assert not second[0].notify
    critical = [
        ObservedFinding(
            source="sentry",
            service="payments",
            signature="99",
            severity=Severity.critical,
            summary="new exceptions",
            current_count=3,
        )
    ]
    escalated = plan_incident_changes(
        [critical], known, now=NOW, interval_seconds=3600, minimum=Severity.medium
    )
    assert escalated[0].action.value == "escalate"
    assert escalated[0].notify
    resolved = [
        KnownIncident(
            fingerprint=fingerprint,
            status="resolved",
            severity=Severity.high,
            last_detected_at=NOW - timedelta(hours=2),
            resolved_at=NOW - timedelta(hours=1),
        )
    ]
    reopened = plan_incident_changes(
        groups, resolved, now=NOW, interval_seconds=3600, minimum=Severity.medium
    )
    assert reopened[0].action.value == "reopen"
    quiet = plan_incident_changes([], known, now=NOW + timedelta(hours=2), interval_seconds=3600, minimum=Severity.medium)
    assert quiet[0].action.value == "resolve"
    assert quiet[0].notify


def test_grafana_failure_does_not_drop_sentry() -> None:
    class Broken:
        def query(self, **kwargs: object) -> MetricSeries:
            _ = kwargs
            raise IntegrationError("HTTP 503")

        def annotations(self, start: object, end: object) -> list[object]:
            _ = (start, end)
            return []

    class Issues:
        def list_issues(self, project: str, query: str) -> list[object]:
            _ = (project, query)

            class Issue:
                id = "9"
                title = "timeout"
                count = 2
                last_seen = "now"
                culprit = ""
                first_seen = ""
                project = "payments"

            return [Issue()]

        def get_latest_event(self, issue_id: str) -> object:
            _ = issue_id
            raise AssertionError("not used")

        def releases(self, project: str) -> list[object]:
            _ = project
            return []

    schedule = ScheduleView(
        services=[{"name": "payments", "datasource_uid": "prom", "metrics": [{"kind": "errors", "metric": "http"}]}],
        sentry_projects=["payments"],
        thresholds={"min_count": 1},
    )
    grafana, grafana_error = collect_grafana(Broken(), schedule, NOW, NOW, {})  # type: ignore[arg-type]
    assert grafana == []
    assert grafana_error == "IntegrationError"
    sentry, sentry_error = collect_sentry(Issues(), schedule, ["payments"], {})  # type: ignore[arg-type]
    assert sentry_error == ""
    assert sentry[0].source == "sentry"
    _ = MetricKind.errors


def test_report_names_the_sources_that_contributed() -> None:
    body = render_report(
        workspace="personal",
        service="payments",
        incident_id=str(uuid4()),
        severity="high",
        status="new",
        first_detected="2026-12-12T13:00:00Z",
        last_updated="2026-12-12T13:05:00Z",
        summary="Payment API slowed down.",
        findings=[
            ObservedFinding(
                source="grafana",
                service="payments",
                signature="latency",
                severity=Severity.high,
                summary="latency increased",
            )
        ],
        hypothesis="Not enough evidence for a root cause.",
        actions=["Inspect the connection pool."],
        confidence="Low",
    )
    assert "Payment API slowed down." in body
    assert "latency increased" in body
    assert "No finding from this source." in body


def test_monitor_page_is_served() -> None:
    app = create_app(Runtime(settings=Settings(), token="local-token"))
    page = TestClient(app).get("/monitor")
    assert page.status_code == 200
    assert "Monitoring" in page.text
