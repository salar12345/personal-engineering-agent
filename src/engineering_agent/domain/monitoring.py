"""Hourly monitoring rules. Detection does not call a model or a vendor."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field

from engineering_agent.domain.enums import Severity
from engineering_agent.domain.graylog_report import (
    graylog_report,
    parse_log,
    short_title,
    shorten,
)
from engineering_agent.domain.observability import log_pattern_key

MIN_INTERVAL_SECONDS = 300
MAX_INTERVAL_SECONDS = 86400
DEFAULT_INTERVAL_SECONDS = 3600
REOPEN_SECONDS = 86400
MAX_ATTEMPTS = 3
_SEVERITY_RANK = {
    Severity.info: 0,
    Severity.low: 1,
    Severity.medium: 2,
    Severity.high: 3,
    Severity.critical: 4,
}


class MonitorAction(StrEnum):
    open = "open"
    update = "update"
    escalate = "escalate"
    reopen = "reopen"
    resolve = "resolve"


class ScheduleView(BaseModel):
    enabled: bool = True
    interval_seconds: int = DEFAULT_INTERVAL_SECONDS
    timezone: str = "UTC"
    grafana_enabled: bool = True
    graylog_enabled: bool = True
    sentry_enabled: bool = True
    notify_summary: bool = False
    notify_min_severity: Severity = Severity.medium
    services: list[dict[str, object]] = Field(default_factory=list)
    sentry_projects: list[str] = Field(default_factory=list)
    sentry_project_cap: int = 10
    thresholds: dict[str, float] = Field(default_factory=dict)
    next_due_at: datetime | None = None


class ObservedFinding(BaseModel):
    source: str
    service: str = ""
    signature: str
    severity: Severity
    summary: str
    current_count: int = 0
    previous_count: int = 0
    detail: str = ""


class KnownIncident(BaseModel):
    fingerprint: str
    status: str
    severity: Severity
    last_detected_at: datetime
    resolved_at: datetime | None = None


class IncidentChange(BaseModel):
    action: MonitorAction
    fingerprint: str
    severity: Severity
    title: str
    service: str = ""
    notify: bool = False


def monitoring_slot(now: datetime, timezone_name: str, interval_seconds: int) -> datetime:
    moment = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    try:
        zone = ZoneInfo(timezone_name or "UTC")
    except ZoneInfoNotFoundError:
        zone = ZoneInfo("UTC")
    interval = max(MIN_INTERVAL_SECONDS, interval_seconds)
    local = moment.astimezone(zone)
    floored = int(local.timestamp()) - (int(local.timestamp()) % interval)
    return datetime.fromtimestamp(floored, tz=UTC)


def valid_timezone(name: str) -> bool:
    try:
        ZoneInfo(name)
    except ZoneInfoNotFoundError:
        return False
    return True


def clamp_interval(seconds: int) -> int:
    return min(MAX_INTERVAL_SECONDS, max(MIN_INTERVAL_SECONDS, seconds))


def normalize_signature(text: str) -> str:
    return " ".join(text.casefold().split())[:180]


def severity_at_least(severity: Severity, minimum: Severity) -> bool:
    return _SEVERITY_RANK[severity] >= _SEVERITY_RANK[minimum]


def ratio_severity(current: int, previous: int, *, ratio: float, minimum: int) -> Severity | None:
    if current < minimum:
        return None
    if previous <= 0:
        return Severity.medium
    growth = current / previous
    if growth < ratio:
        return None
    if growth >= ratio * 2 or current >= minimum * 5:
        return Severity.high
    return Severity.medium


def metric_finding(
    *,
    service: str,
    kind: str,
    metric: str,
    current: float | None,
    previous: float | None,
    thresholds: dict[str, float],
) -> ObservedFinding | None:
    if current is None:
        return None
    ratio_key = "latency_ratio" if kind == "latency" else "ratio"
    default_ratio = 2.0 if kind == "latency" else 3.0
    ratio = float(thresholds.get(ratio_key, default_ratio))
    minimum = int(thresholds.get("min_count", 1 if kind in {"latency", "cpu", "memory"} else 20))
    current_count = max(0, int(round(current * 1000)))
    previous_count = 0 if previous is None else max(0, int(round(previous * 1000)))
    if kind in {"latency", "cpu", "memory"}:
        minimum = max(minimum, 1)
    severity = ratio_severity(current_count, previous_count, ratio=ratio, minimum=minimum)
    if severity is None:
        return None
    return ObservedFinding(
        source="grafana",
        service=service,
        signature=normalize_signature(f"{kind}:{metric}"),
        severity=severity,
        summary=f"{service} {kind} {metric} moved from {previous_count} to {current_count} milli-units.",
        current_count=current_count,
        previous_count=previous_count,
    )


PLATFORM_PREFIX = "platform:"


def wants_platforms(entries: list[str]) -> bool:
    return any(entry.strip().casefold().startswith(PLATFORM_PREFIX) for entry in entries)


def resolve_sentry_projects(entries: list[str], platforms: dict[str, str]) -> list[str]:
    """Expand `platform:python` into every project whose platform is python or python-*.

    Plain entries are project slugs and keep their order. Duplicates are dropped.
    """
    chosen: list[str] = []
    for raw in entries:
        entry = raw.strip()
        if not entry:
            continue
        if entry.casefold().startswith(PLATFORM_PREFIX):
            wanted = entry[len(PLATFORM_PREFIX) :].strip().casefold()
            matches = sorted(
                slug
                for slug, platform in platforms.items()
                if wanted
                and (platform.casefold() == wanted or platform.casefold().startswith(wanted + "-"))
            )
        else:
            matches = [entry]
        for slug in matches:
            if slug not in chosen:
                chosen.append(slug)
    return chosen


def graylog_scopes(services: list[dict[str, object]]) -> list[tuple[str, tuple[str, ...]]]:
    """Services that name Graylog streams, as (service, streams)."""
    scopes: list[tuple[str, tuple[str, ...]]] = []
    for item in services:
        name = str(item.get("name") or "").strip()
        streams = item.get("graylog_streams")
        if not name or not isinstance(streams, list):
            continue
        cleaned = tuple(str(stream).strip() for stream in streams if str(stream).strip())
        if cleaned:
            scopes.append((name, cleaned))
    return scopes


def sentry_owners(services: list[dict[str, object]]) -> dict[str, str]:
    """Sentry project slug to the service name that lists it under sentry_projects."""
    owners: dict[str, str] = {}
    for item in services:
        name = str(item.get("name") or "").strip()
        projects = item.get("sentry_projects")
        if not name or not isinstance(projects, list):
            continue
        for project in projects:
            slug = str(project).strip()
            if slug:
                owners.setdefault(slug, name)
    return owners


def monitored_services(services: list[dict[str, object]], projects: list[str]) -> list[str]:
    """Every service a run checks: configured names, then Sentry projects under their owner."""
    owners = sentry_owners(services)
    names: list[str] = []
    for item in services:
        name = str(item.get("name") or "").strip()
        if name and name not in names:
            names.append(name)
    for project in projects:
        name = owners.get(project, project)
        if name not in names:
            names.append(name)
    return names


TASK_STATUSES = ("open", "handed_off", "dismissed")


def clean_task(status: str, assignee: str, ref: str, note: str) -> tuple[str, str, str, str] | str:
    """Validate a task change. Returns the cleaned fields, or a reason it was refused."""
    status = status.strip()
    if status not in TASK_STATUSES:
        return "task status is not recognized"
    assignee = " ".join(assignee.split())[:120]
    ref = ref.strip()[:120]
    note = note.strip()[:2000]
    if status == "handed_off" and not assignee:
        return "name the developer the task is handed to"
    if status == "open":
        return status, "", "", note
    return status, assignee, ref, note


def log_findings(
    patterns: list[tuple[str, int]],
    previous: dict[str, int],
    services: list[str],
    thresholds: dict[str, float],
) -> list[ObservedFinding]:
    ratio = float(thresholds.get("ratio", 3.0))
    minimum = int(thresholds.get("min_count", 20))
    found: list[ObservedFinding] = []
    for message, count in patterns:
        signature = normalize_signature(log_pattern_key(message))
        if not signature:
            continue
        severity = ratio_severity(count, previous.get(signature, 0), ratio=ratio, minimum=minimum)
        if severity is None:
            continue
        service = ""
        lowered = message.casefold()
        for name in services:
            if name and name.casefold() in lowered:
                service = name
                break
        found.append(
            ObservedFinding(
                source="graylog",
                service=service,
                signature=signature,
                severity=severity,
                summary=f"Log pattern occurred {count} times (previous {previous.get(signature, 0)}).",
                current_count=count,
                previous_count=previous.get(signature, 0),
                detail=message[:500],
            )
        )
    return found


def sentry_findings(
    issues: list[tuple[str, str, int, str, str]],
    previous: dict[str, tuple[int, str]],
    *,
    kind: str,
    thresholds: dict[str, float],
) -> list[ObservedFinding]:
    """issues are (id, title, count, last_seen, project). kind is new, regressed, or unresolved."""
    ratio = float(thresholds.get("ratio", 3.0))
    minimum = int(thresholds.get("min_count", 5))
    found: list[ObservedFinding] = []
    for issue_id, title, count, last_seen, project in issues:
        prior_count, prior_seen = previous.get(issue_id, (0, ""))
        if kind == "unresolved" and count == prior_count and last_seen == prior_seen:
            continue
        if kind == "new":
            severity = Severity.high
        elif kind == "regressed":
            severity = Severity.high
        else:
            grown = ratio_severity(count, prior_count, ratio=ratio, minimum=minimum)
            if grown is None:
                continue
            severity = grown
        found.append(
            ObservedFinding(
                source="sentry",
                service=project,
                signature=issue_id,
                severity=severity,
                summary=f"{project}: {title}",
                current_count=count,
                previous_count=prior_count,
                detail=last_seen,
            )
        )
    return found


def correlate(findings: list[ObservedFinding]) -> list[list[ObservedFinding]]:
    if not findings:
        return []
    parent = list(range(len(findings)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(left: int, right: int) -> None:
        root_left, root_right = find(left), find(right)
        if root_left != root_right:
            parent[root_right] = root_left

    by_service: dict[str, list[int]] = {}
    by_signature: dict[str, list[int]] = {}
    for index, finding in enumerate(findings):
        if finding.service.strip():
            by_service.setdefault(finding.service.casefold(), []).append(index)
        by_signature.setdefault(finding.signature, []).append(index)
    for indexes in list(by_service.values()) + list(by_signature.values()):
        for other in indexes[1:]:
            union(indexes[0], other)
    groups: dict[int, list[ObservedFinding]] = {}
    for index, finding in enumerate(findings):
        groups.setdefault(find(index), []).append(finding)
    return list(groups.values())


def group_fingerprint(findings: list[ObservedFinding]) -> str:
    services = sorted({item.service.casefold() for item in findings if item.service.strip()})
    if len(services) == 1:
        return f"service:{services[0]}"
    if services:
        return "services:" + ",".join(services)
    signature = max(findings, key=lambda item: _SEVERITY_RANK[item.severity]).signature
    digest = hashlib.sha256(signature.encode()).hexdigest()[:16]
    return f"sig:{digest}"


def _max_severity(findings: list[ObservedFinding]) -> Severity:
    return max((item.severity for item in findings), key=lambda item: _SEVERITY_RANK[item])


SOURCE_NAMES = {"grafana": "Grafana", "graylog": "Graylog", "sentry": "Sentry"}

_shorten = shorten


def finding_headline(finding: ObservedFinding) -> str:
    if finding.source == "graylog" and finding.detail:
        return short_title(parse_log(finding.detail))
    summary = finding.summary
    if (
        finding.source == "sentry"
        and finding.service
        and summary.startswith(finding.service + ": ")
    ):
        summary = summary[len(finding.service) + 2 :]
    return _shorten(summary, 140)


def _ordered(findings: list[ObservedFinding]) -> list[ObservedFinding]:
    return sorted(
        findings,
        key=lambda item: (-_SEVERITY_RANK[item.severity], -item.current_count, item.signature),
    )


def _merged(findings: list[ObservedFinding]) -> list[ObservedFinding]:
    """One entry per problem: log lines with the same headline are added together."""
    merged: dict[tuple[str, str], ObservedFinding] = {}
    for item in _ordered(findings):
        key = (item.source, finding_headline(item) if item.source == "graylog" else item.signature)
        kept = merged.get(key)
        if kept is None:
            merged[key] = item
        else:
            merged[key] = kept.model_copy(
                update={
                    "current_count": kept.current_count + item.current_count,
                    "previous_count": kept.previous_count + item.previous_count,
                }
            )
    return _ordered(list(merged.values()))


def _title(findings: list[ObservedFinding]) -> str:
    ordered = _merged(findings)
    lead = ordered[0]
    service = lead.service or next((item.service for item in ordered if item.service), "")
    what = finding_headline(lead)
    title = f"{service}: {what}" if service else what
    if len(ordered) > 1:
        title += f" (+{len(ordered) - 1} more)"
    return title[:200]


def _finding_sentence(finding: ObservedFinding) -> str:
    what = finding_headline(finding)
    if finding.source == "graylog":
        before = (
            "not seen in the previous check"
            if finding.previous_count == 0
            else f"{finding.previous_count} in the previous check"
        )
        return f"{what} — logged {finding.current_count} times in this check ({before})."
    if finding.source == "sentry":
        grown = (
            "new since the previous check"
            if finding.previous_count == 0
            else f"{finding.previous_count} at the previous check"
        )
        return f"{what} — {finding.current_count} events in total ({grown})."
    return finding.summary


def _other_sources(findings: list[ObservedFinding]) -> list[str]:
    lines: list[str] = []
    for item in _merged(findings):
        if item.source == "graylog":
            continue
        line = f"- **{SOURCE_NAMES.get(item.source, item.source)}:** {_finding_sentence(item)}"
        if item.source == "sentry":
            seen = f", last seen {item.detail}" if item.detail else ""
            line += f" Sentry issue `{item.signature}`{seen}."
        lines.append(line)
    return lines


def describe_incident(
    findings: list[ObservedFinding],
    service: str = "",
    previous_rows: list[dict[str, Any]] | None = None,
    history_rows: list[dict[str, Any]] | None = None,
) -> str:
    """Markdown for the incident description: the Graylog report, then other sources."""
    if not findings:
        return ""
    ordered = _merged(findings)
    service = service or next((item.service for item in ordered if item.service), "")
    others = _other_sources(findings)
    if not any(item.source == "graylog" for item in findings):
        count = len(ordered)
        signals = "1 signal" if count == 1 else f"{count} signals"
        sources = sorted({SOURCE_NAMES.get(item.source, item.source) for item in ordered})
        head = (
            f"{service or 'An unidentified service'}: {signals} from {', '.join(sources)}, "
            f"highest severity {ordered[0].severity.value}."
        )
        return "\n".join([head, "", *others[:10]])
    _summary, report = graylog_report(
        findings, previous_rows, service=service, level=2, history_rows=history_rows
    )
    if others:
        report += "\n\n## Other Sources\n\n" + "\n".join(others[:10])
    return report


def incident_summary(
    findings: list[ObservedFinding],
    service: str = "",
    previous_rows: list[dict[str, Any]] | None = None,
    history_rows: list[dict[str, Any]] | None = None,
) -> str:
    """One or two sentences for the report's executive summary."""
    if any(item.source == "graylog" for item in findings):
        summary, _report = graylog_report(
            findings, previous_rows, service=service, history_rows=history_rows
        )
        others = [item for item in _merged(findings) if item.source != "graylog"]
        if others:
            names = sorted({SOURCE_NAMES.get(item.source, item.source) for item in others})
            summary += f" {len(others)} related signals came from {', '.join(names)}."
        return summary
    return describe_incident(findings, service).split("\n", 1)[0]


def plan_incident_changes(
    groups: list[list[ObservedFinding]],
    known: list[KnownIncident],
    *,
    now: datetime,
    interval_seconds: int,
    minimum: Severity,
    reopen_seconds: int = REOPEN_SECONDS,
) -> list[IncidentChange]:
    moment = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    by_fingerprint = {item.fingerprint: item for item in known}
    seen: set[str] = set()
    changes: list[IncidentChange] = []
    for group in groups:
        fingerprint = group_fingerprint(group)
        seen.add(fingerprint)
        severity = _max_severity(group)
        title = _title(group)
        service = next((item.service for item in group if item.service), "")
        current = by_fingerprint.get(fingerprint)
        if current is None or (
            current.status == "resolved"
            and current.resolved_at is not None
            and moment - current.resolved_at > timedelta(seconds=reopen_seconds)
        ):
            changes.append(
                IncidentChange(
                    action=MonitorAction.open,
                    fingerprint=fingerprint,
                    severity=severity,
                    title=title,
                    service=service,
                    notify=severity_at_least(severity, minimum),
                )
            )
            continue
        if current.status == "resolved":
            changes.append(
                IncidentChange(
                    action=MonitorAction.reopen,
                    fingerprint=fingerprint,
                    severity=severity,
                    title=title,
                    service=service,
                    notify=severity_at_least(severity, minimum),
                )
            )
            continue
        if _SEVERITY_RANK[severity] > _SEVERITY_RANK[current.severity]:
            changes.append(
                IncidentChange(
                    action=MonitorAction.escalate,
                    fingerprint=fingerprint,
                    severity=severity,
                    title=title,
                    service=service,
                    notify=severity_at_least(severity, minimum),
                )
            )
            continue
        changes.append(
            IncidentChange(
                action=MonitorAction.update,
                fingerprint=fingerprint,
                severity=current.severity,
                title=title,
                service=service,
                notify=False,
            )
        )
    quiet_before = moment - timedelta(seconds=max(MIN_INTERVAL_SECONDS, interval_seconds))
    for incident in known:
        if incident.status == "resolved" or incident.fingerprint in seen:
            continue
        if incident.last_detected_at > quiet_before:
            continue
        changes.append(
            IncidentChange(
                action=MonitorAction.resolve,
                fingerprint=incident.fingerprint,
                severity=incident.severity,
                title="",
                notify=severity_at_least(incident.severity, minimum),
            )
        )
    return changes


def render_report(
    *,
    workspace: str,
    service: str,
    incident_id: str,
    severity: str,
    status: str,
    first_detected: str,
    last_updated: str,
    summary: str,
    findings: list[ObservedFinding],
    hypothesis: str,
    actions: list[str],
    confidence: str,
    previous_rows: list[dict[str, Any]] | None = None,
    history_rows: list[dict[str, Any]] | None = None,
) -> str:
    sections: dict[str, list[str]] = {name: [] for name in ("grafana", "graylog", "sentry")}
    for finding in findings:
        bucket = sections.get(finding.source)
        line = f"- {_finding_sentence(finding)}"
        if finding.source == "graylog" and finding.detail:
            line += f"\n  Sample: {_shorten(finding.detail, 300)}"
        elif finding.source == "sentry":
            line += f"\n  Sentry issue {finding.signature}"
        if bucket is None:
            sections.setdefault(finding.source, []).append(line)
        else:
            bucket.append(line)

    def block(name: str) -> str:
        lines = sections.get(name) or ["- No finding from this source."]
        return "\n".join(lines)

    _gl_summary, graylog_section = graylog_report(findings, previous_rows, service=service, level=4)
    steps = "\n".join(f"{index}. {step}" for index, step in enumerate(actions, start=1))
    if not steps:
        steps = "1. Review the evidence before changing production."
    return (
        "# Monitoring Incident Report\n\n"
        "## General Information\n\n"
        f"Workspace: {workspace}\n"
        f"Service: {service or 'unspecified'}\n"
        f"Incident ID: {incident_id}\n"
        f"Severity: {severity}\n"
        f"Status: {status}\n"
        f"First Detected: {first_detected}\n"
        f"Last Updated: {last_updated}\n\n"
        "## Executive Summary\n\n"
        f"{summary}\n\n"
        "## Findings\n\n"
        f"### Grafana\n{block('grafana')}\n\n"
        f"### Graylog\n\n{graylog_section}\n\n"
        f"### Sentry\n{block('sentry')}\n\n"
        "## Correlation Analysis\n\n"
        "Findings that share a service name or the same error signature are one incident.\n\n"
        "## Potential Root Cause\n\n"
        f"{hypothesis or 'Not enough evidence for a root cause.'}\n\n"
        "## Business and Technical Impact\n\n"
        f"Affected service: {service or 'not identified'}.\n\n"
        "## Recommended Actions\n\n"
        f"{steps}\n\n"
        "## Confidence Level\n\n"
        f"{confidence}\n\n"
        "## Evidence\n\n"
        "Stored monitoring findings for this incident. No metric or log line was invented.\n"
    )
