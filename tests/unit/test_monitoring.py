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
    first = plan_incident_changes(
        groups, [], now=NOW, interval_seconds=3600, minimum=Severity.medium
    )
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
    quiet = plan_incident_changes(
        [], known, now=NOW + timedelta(hours=2), interval_seconds=3600, minimum=Severity.medium
    )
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
        services=[
            {
                "name": "payments",
                "datasource_uid": "prom",
                "metrics": [{"kind": "errors", "metric": "http"}],
            }
        ],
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
    assert "Turn off" in page.text


def test_platform_entries_expand_to_matching_sentry_projects() -> None:
    from engineering_agent.domain.monitoring import resolve_sentry_projects, wants_platforms

    platforms = {
        "serp": "python",
        "crawler": "python-django",
        "pythonic": "pythonish",
        "payment": "php",
        "chat-api": "go-http",
    }
    entries = ["platform:python", "payment", "trumpet-5-23", "serp"]
    assert wants_platforms(entries)
    assert not wants_platforms(["payment"])
    assert resolve_sentry_projects(entries, platforms) == [
        "crawler",
        "serp",
        "payment",
        "trumpet-5-23",
    ]
    assert resolve_sentry_projects(["platform:python"], {}) == []


def test_graylog_checks_each_service_in_its_own_streams() -> None:
    from engineering_agent.application.monitoring import collect_graylog
    from engineering_agent.domain.observability import LogPattern

    class Logs:
        def __init__(self) -> None:
            self.calls: list[tuple[str, ...]] = []

        def patterns(self, **kwargs: object) -> list[LogPattern]:
            streams = kwargs.get("streams")
            assert isinstance(streams, tuple)
            self.calls.append(streams)
            if streams == ("payment",):
                raise IntegrationError("HTTP 503")
            return [LogPattern(message="SQLSTATE connection refused", count=40)]

    schedule = ScheduleView(
        services=[
            {"name": "payment", "graylog_streams": ["payment"]},
            {"name": "trumpet", "graylog_streams": ["Trumpet Console log", "Trumpet Error web"]},
            {"name": "serp"},
        ],
        thresholds={"min_count": 1},
    )
    logs = Logs()
    found, error = collect_graylog(logs, schedule, NOW, NOW, {})  # type: ignore[arg-type]
    assert logs.calls == [("payment",), ("Trumpet Console log", "Trumpet Error web")]
    assert error == "IntegrationError"
    assert [item.service for item in found] == ["trumpet"]


def test_log_lines_that_differ_only_by_ids_share_a_pattern() -> None:
    from engineering_agent.domain.observability import log_pattern_key

    first = "Dec 13 13:32:44 web13_gr trumpet ERROR: payment 6720498 failed 0a1b2c3d4e5f6a7b"
    second = "Dec 13 13:40:02 web08_gr trumpet ERROR: payment 6720511 failed 9f8e7d6c5b4a3f2e"
    assert log_pattern_key(first) == log_pattern_key(second)
    assert log_pattern_key(first) != log_pattern_key("trumpet ERROR: elastic flush failed")


def test_sentry_skips_regressed_search_the_server_rejects() -> None:
    class OldSentry:
        def __init__(self) -> None:
            self.queries: list[str] = []

        def list_issues(self, project: str, query: str) -> list[object]:
            self.queries.append(f"{project}|{query}")
            if query == "is:regressed":
                raise IntegrationError("HTTP 400")
            return []

    source = OldSentry()
    schedule = ScheduleView(sentry_project_cap=5)
    found, error = collect_sentry(source, schedule, ["serp", "payment"], {})  # type: ignore[arg-type]
    assert found == []
    assert error == ""
    assert source.queries.count("serp|is:regressed") == 1
    assert "payment|is:regressed" not in source.queries
    assert "payment|is:unresolved lastSeen:-1h" in source.queries


def test_sentry_findings_use_the_service_that_owns_the_project() -> None:
    from engineering_agent.domain.monitoring import sentry_owners

    class Issues:
        def list_issues(self, project: str, query: str) -> list[object]:
            if query != "is:unresolved firstSeen:-1h":
                return []

            class Issue:
                id = f"{project}-1"
                title = "boom"
                count = 9
                last_seen = "now"

            return [Issue()]

    services: list[dict[str, object]] = [
        {"name": "trumpet", "sentry_projects": ["trumpet-5-23"], "graylog_streams": ["x"]},
        {"name": "payment"},
    ]
    assert sentry_owners(services) == {"trumpet-5-23": "trumpet"}
    schedule = ScheduleView(services=services)
    found, _error = collect_sentry(Issues(), schedule, ["trumpet-5-23", "serp"], {})  # type: ignore[arg-type]
    assert sorted(item.service for item in found) == ["serp", "trumpet"]


def test_reports_endpoint_filters_by_service() -> None:
    class Monitor:
        def reports(self, service: str | None = None) -> list[dict[str, object]]:
            rows: list[dict[str, object]] = [
                {"id": "1", "service": "trumpet", "body": "# trumpet"},
                {"id": "2", "service": "payment", "body": "# payment"},
            ]
            return [row for row in rows if service is None or row["service"] == service]

    app = create_app(Runtime(settings=Settings(), token="local-token", monitor=Monitor()))  # type: ignore[arg-type]
    client = TestClient(app)
    headers = {"Authorization": "Bearer local-token"}
    assert len(client.get("/v1/monitoring/reports", headers=headers).json()) == 2
    only = client.get(
        "/v1/monitoring/reports", params={"service": "payment"}, headers=headers
    ).json()
    assert [row["id"] for row in only] == ["2"]


def test_monitored_services_lists_every_checked_service_once() -> None:
    from engineering_agent.domain.monitoring import monitored_services

    services: list[dict[str, object]] = [
        {"name": "payment", "sentry_projects": ["payment"]},
        {"name": "trumpet", "sentry_projects": ["trumpet-5-23"]},
    ]
    assert monitored_services(services, ["catalog", "serp", "payment", "trumpet-5-23"]) == [
        "payment",
        "trumpet",
        "catalog",
        "serp",
    ]


def test_task_needs_a_developer_before_it_is_handed_off() -> None:
    from engineering_agent.domain.monitoring import clean_task

    assert clean_task("handed_off", "  ", "", "") == "name the developer the task is handed to"
    assert clean_task("closed", "Nima", "", "") == "task status is not recognized"
    assert clean_task("handed_off", " Nima   Seifi ", " SEL-12 ", " check the worker ") == (
        "handed_off",
        "Nima Seifi",
        "SEL-12",
        "check the worker",
    )
    assert clean_task("open", "Nima", "SEL-12", "") == ("open", "", "", "")
    assert clean_task("dismissed", "", "", "noise") == ("dismissed", "", "", "noise")


def test_task_endpoint_refuses_a_handoff_without_a_developer() -> None:
    from engineering_agent.core.errors import InvalidRequest
    from engineering_agent.domain.monitoring import clean_task

    class Monitor:
        def set_task(self, incident_id: str, payload: dict[str, object]) -> dict[str, object]:
            cleaned = clean_task(
                str(payload["status"]), str(payload["assignee"]), str(payload["ref"]), ""
            )
            if isinstance(cleaned, str):
                raise InvalidRequest(cleaned)
            return {"id": incident_id, "task_status": cleaned[0], "assignee": cleaned[1]}

    app = create_app(Runtime(settings=Settings(), token="local-token", monitor=Monitor()))  # type: ignore[arg-type]
    client = TestClient(app)
    headers = {"Authorization": "Bearer local-token"}
    refused = client.post(
        "/v1/monitoring/incidents/abc/task", json={"status": "handed_off"}, headers=headers
    )
    assert refused.status_code == 400
    handed = client.post(
        "/v1/monitoring/incidents/abc/task",
        json={"status": "handed_off", "assignee": "Nima"},
        headers=headers,
    )
    assert handed.json() == {"id": "abc", "task_status": "handed_off", "assignee": "Nima"}
    page = client.get("/monitor").text
    assert "Waiting for a developer" in page


def test_log_headline_keeps_only_the_readable_error() -> None:
    from engineering_agent.domain.graylog_report import log_headline

    assert (
        log_headline(
            "Dec 13 13:38:00 web08-worker trumpet ERROR: [UploadVideoToArvanWorker] "
            "Listing (Add) not found for video: 182403[-6b1e6e5b7498f2.46645707]"
        )
        == "[UploadVideoToArvanWorker] Listing (Add) not found for video: 182403"
    )
    assert (
        log_headline(
            '{"message":"[SamanV2][VERIFICATION_FAILED] Verification failed, context: '
            '{\\"payment\\":\\"6720\\"}","level":400}'
        )
        == "[SamanV2][VERIFICATION_FAILED] Verification failed"
    )
    assert (
        log_headline(
            "Dec 13 13:32:41 web10_gr nginx: 2026/12/13 13:32:41 [error] 66#66: *1884501 "
            'FastCGI sent in stderr: "PHP message: boom"'
        )
        == 'FastCGI sent in stderr: "PHP message: boom"'
    )
    assert log_headline("message: 'InAppException: service call error received',") == (
        "InAppException: service call error received"
    )


def test_incident_title_and_description_say_what_happened() -> None:
    from engineering_agent.domain.monitoring import _title, describe_incident

    log = ObservedFinding(
        source="graylog",
        service="trumpet",
        signature="sig",
        severity=Severity.medium,
        summary="Log pattern occurred 27 times (previous 0).",
        current_count=27,
        detail="Dec 13 13:38:00 web08-worker trumpet ERROR: [Upload] Listing not found[-6b1e6e5b7498f2.4]",
    )
    issue = ObservedFinding(
        source="sentry",
        service="trumpet",
        signature="4412",
        severity=Severity.high,
        summary="trumpet: InvalidArgumentException: Expected string",
        current_count=9,
        detail="2026-12-13T10:00:00Z",
    )
    assert _title([log]) == "trumpet: Upload: Listing not found"
    assert _title([log, issue]) == "trumpet: InvalidArgumentException: Expected string (+1 more)"
    text = describe_incident([log, issue], "trumpet")
    assert text.startswith("### Newly Detected Graylog Errors")
    assert "### 1. Upload: Listing not found" in text
    assert "- **Occurrences:** 27" in text
    assert "- **Status:** Newly detected" in text
    assert "## Other Sources" in text
    assert "Sentry issue `4412`, last seen 2026-12-13T10:00:00Z." in text


def test_the_same_error_from_different_hosts_is_one_pattern() -> None:
    from engineering_agent.domain.monitoring import _title, describe_incident
    from engineering_agent.domain.observability import log_pattern_key

    first = (
        'Dec 13 14:30:13 web13_gr trumpet ERROR: No hash for the link {"hash":"aaae4230318976c4"}'
    )
    second = (
        'Dec 13 14:30:12 web10_rd trumpet ERROR: No hash for the link {"hash":"b1e60b462038ef1c"}'
    )
    assert log_pattern_key(first) == log_pattern_key(second)
    findings = [
        ObservedFinding(
            source="graylog",
            service="trumpet",
            signature=key,
            severity=Severity.medium,
            summary="",
            current_count=count,
            detail=line,
        )
        for key, count, line in (("a", 27, first), ("b", 22, second))
    ]
    assert _title(findings) == "trumpet: No hash for the link"
    text = describe_incident(findings, "trumpet")
    assert "1 distinct error pattern" in text
    assert "- **Occurrences:** 49" in text


def _log(detail: str, current: int, previous: int = 0, service: str = "trumpet") -> ObservedFinding:
    return ObservedFinding(
        source="graylog",
        service=service,
        signature=detail[:40],
        severity=Severity.medium,
        summary="",
        current_count=current,
        previous_count=previous,
        detail=detail,
    )


PROXY = (
    "Dec 13 13:37:25 web10-worker trumpet ERROR: [ProxyService][UserOnlineSinglePackage] "
    'Failed to get response, reason:s:36:"{"detail":"User package not found."}"; '
    "response code:404[-6b1e6e4c9b2077.49082245]"
)
WORKER = (
    "Dec 13 13:37:25 web10-worker trumpet ERROR: [_WORKER_ERROR_][UpdateOnlineShopPackageOrder] "
    "user shop package fetch failed![-6b1e6e4c9b2077.49082245,116095,103201,"
    "a3456df6-47dc-41b8-b059-c93a655b84f7]"
)
VIDEO = (
    "Dec 13 13:38:00 web08-worker trumpet ERROR: [UploadVideoToArvanWorker] "
    "Listing (Add) not found for video: 182403[-6b1e6e5b7498f2.46645707]"
)


def test_graylog_report_follows_the_agreed_format() -> None:
    from engineering_agent.domain.graylog_report import graylog_report

    previous = [
        {
            "source": "graylog",
            "service": "trumpet",
            "signature": "x",
            "current_count": 9,
            "detail": VIDEO.replace("182403", "990001"),
        },
        {
            "source": "graylog",
            "service": "trumpet",
            "signature": "y",
            "current_count": 4,
            "detail": "Dec 13 12:30:00 web08-worker trumpet ERROR: [Elastic][FLUSH] bulk failed",
        },
        {
            "source": "graylog",
            "service": "payment",
            "signature": "z",
            "current_count": 4,
            "detail": "Dec 13 12:30:00 web01 payment ERROR: other service",
        },
    ]
    summary, text = graylog_report(
        [_log(PROXY, 36), _log(WORKER, 28, previous=28), _log(VIDEO, 20, previous=9)],
        previous,
        service="trumpet",
    )
    assert summary.startswith("Graylog reported 3 distinct error patterns for `trumpet` with 84")
    assert "1 newly detected, 1 increased, 1 recurring at the same rate" in summary
    assert "1 pattern from the previous check was not reported in this one" in summary
    assert "### 1. ProxyService / UserOnlineSinglePackage: Failed to get response" in text
    assert "- **Severity:** ERROR" in text
    assert "- **Component:** `trumpet → ProxyService / UserOnlineSinglePackage`" in text
    assert "HTTP status `404`" in text
    assert "Correlation ID `-6b1e6e4c9b2077.49082245`" in text
    assert "UUID `a3456df6-47dc-41b8-b059-c93a655b84f7`" in text
    assert "video `182403`" in text
    assert "- **Status:** Newly detected" in text
    assert "- **Status:** Increased (from 9 to 20)" in text
    assert "- **Status:** Recurring (28 in the previous check as well)" in text
    assert "```text\n" + PROXY + "\n```" in text
    assert (
        "Elastic / FLUSH: bulk failed — 4 occurrences in the previous check; not reported" in text
    )
    assert "other service" not in text
    assert "| Error patterns detected | 3 |" in text
    assert "| Total occurrences | 84 |" in text
    assert "| Newly detected patterns | 1 |" in text
    assert "| Recurring patterns | 2 |" in text
    assert "| Resolved patterns | 1 |" in text
    assert "## Recommended Investigation Priorities" in text
    assert (
        "**Related (confirmed by the logs):** shares correlation ID `-6b1e6e4c9b2077.49082245`"
        in text
    )
    assert "Root causes are not stated" in text


def test_graylog_report_reads_monolog_json_and_skips_non_errors() -> None:
    from engineering_agent.domain.graylog_report import graylog_report

    saman = (
        '{"message":"[SamanV2][VERIFICATION_FAILED] Verification failed","context":'
        '{"payment":"6720498","gateway":"saman"},"level":400,"level_name":"ERROR",'
        '"channel":"payment","datetime":"2026-12-13T13:40:00+03:30"}'
    )
    info = '{"message":"Payment verified","level":200,"channel":"payment"}'
    _summary, text = graylog_report(
        [_log(saman, 25, service="payment"), _log(info, 30, service="payment")]
    )
    assert "- **Severity:** ERROR" in text
    assert "- **Component:** `payment → SamanV2 / VERIFICATION_FAILED`" in text
    assert "payment `6720498`" in text and "gateway `saman`" in text
    assert "Sample time `2026-12-13T13:40:00+03:30`" in text
    assert "Payment verified — INFO, 30 occurrences. Not counted as an error." in text
    assert "| Error patterns detected | 1 |" in text
    assert "| Total occurrences | 25 |" in text


def test_graylog_report_says_when_nothing_new_was_found() -> None:
    from engineering_agent.domain.graylog_report import graylog_report

    summary, text = graylog_report([], [], service="payment")
    assert summary == "No new Graylog error patterns were detected for `payment` in this check."
    assert "| Error patterns detected | 0 |" in text
    assert "Recommended Investigation Priorities" not in text


def test_a_pattern_from_an_earlier_check_is_not_called_new() -> None:
    from engineering_agent.domain.graylog_report import graylog_report

    history = [
        {
            "source": "graylog",
            "service": "trumpet",
            "detail": VIDEO.replace("182403", "182500"),
            "created_at": "2026-12-13T10:07:39+00:00",
        },
    ]
    summary, text = graylog_report(
        [_log(VIDEO, 20), _log(PROXY, 36)], [], service="trumpet", history_rows=history
    )
    assert (
        "- **Status:** Recurring (last seen in an earlier check at 2026-12-13 10:07 UTC, not in the previous one)"
        in text
    )
    assert "1 newly detected" in summary
    assert "1 seen in an earlier check but not in the previous one" in summary
    assert "| Newly detected patterns | 1 |" in text
    assert "| Recurring patterns | 1 |" in text


def test_resolved_patterns_stay_within_the_incident_service() -> None:
    from engineering_agent.domain.graylog_report import graylog_report

    previous = [
        {
            "source": "graylog",
            "service": "trumpet",
            "signature": "x",
            "current_count": 70,
            "detail": VIDEO,
        }
    ]
    _summary, text = graylog_report([], previous, service="")
    assert "Resolved since the previous check" not in text
    _summary, text = graylog_report([], previous, service="trumpet")
    assert "Resolved since the previous check" in text
