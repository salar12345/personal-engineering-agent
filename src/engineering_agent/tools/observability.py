"""Read-only observability tools. They return redacted JSON."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from engineering_agent.domain.enums import MetricKind, Permission
from engineering_agent.domain.llm import ToolSpec
from engineering_agent.integrations.grafana.port import MetricsSource
from engineering_agent.integrations.graylog.port import LogSource
from engineering_agent.integrations.sentry.port import ErrorTracker
from engineering_agent.tools.port import Tool, WorkspaceContext


def _parse_time(value: object) -> datetime:
    if isinstance(value, datetime):
        return value
    text = str(value)
    parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def observability_tools(
    metrics: MetricsSource | None = None,
    logs: LogSource | None = None,
    errors: ErrorTracker | None = None,
) -> list[Tool]:
    tools: list[Tool] = []

    def spec(name: str, description: str, parameters: dict[str, Any]) -> ToolSpec:
        return ToolSpec(
            name=name, description=description, parameters=parameters, permission=Permission.read
        )

    if metrics is not None:

        def search(ctx: WorkspaceContext, arguments: dict[str, object]) -> str:
            _ = ctx
            found = metrics.search_dashboards(str(arguments.get("query", "")))
            return json.dumps([item.model_dump() for item in found])

        def dashboard(ctx: WorkspaceContext, arguments: dict[str, object]) -> str:
            _ = ctx
            detail = metrics.get_dashboard(str(arguments["uid"]))
            return detail.model_dump_json()

        def query(ctx: WorkspaceContext, arguments: dict[str, object]) -> str:
            _ = ctx
            series = metrics.query(
                datasource_uid=str(arguments["datasource_uid"]),
                kind=MetricKind(str(arguments["kind"])),
                metric=str(arguments["metric"]),
                service=str(arguments["service"]),
                start=_parse_time(arguments["start"]),
                end=_parse_time(arguments["end"]),
            )
            return series.model_dump_json()

        def annotations(ctx: WorkspaceContext, arguments: dict[str, object]) -> str:
            _ = ctx
            found = metrics.annotations(
                _parse_time(arguments["start"]), _parse_time(arguments["end"])
            )
            return json.dumps([item.model_dump(mode="json") for item in found])

        tools.extend(
            [
                Tool(
                    spec(
                        "grafana_search_dashboards",
                        "Search dashboards.",
                        {"type": "object", "properties": {"query": {"type": "string"}}},
                    ),
                    search,
                ),
                Tool(
                    spec(
                        "grafana_get_dashboard",
                        "Read a dashboard.",
                        {
                            "type": "object",
                            "properties": {"uid": {"type": "string"}},
                            "required": ["uid"],
                        },
                    ),
                    dashboard,
                ),
                Tool(
                    spec(
                        "grafana_query",
                        "Run a templated metrics query.",
                        {
                            "type": "object",
                            "properties": {
                                "datasource_uid": {"type": "string"},
                                "kind": {"type": "string"},
                                "metric": {"type": "string"},
                                "service": {"type": "string"},
                                "start": {"type": "string"},
                                "end": {"type": "string"},
                            },
                            "required": [
                                "datasource_uid",
                                "kind",
                                "metric",
                                "service",
                                "start",
                                "end",
                            ],
                        },
                    ),
                    query,
                ),
                Tool(
                    spec(
                        "grafana_annotations",
                        "Read annotations.",
                        {
                            "type": "object",
                            "properties": {"start": {"type": "string"}, "end": {"type": "string"}},
                            "required": ["start", "end"],
                        },
                    ),
                    annotations,
                ),
            ]
        )
    if logs is not None:

        def search_logs(ctx: WorkspaceContext, arguments: dict[str, object]) -> str:
            events = logs.search(
                query=str(arguments.get("query", "*")),
                start=_parse_time(arguments["start"]),
                end=_parse_time(arguments["end"]),
                service=str(arguments["service"]) if arguments.get("service") else None,
                allow_wide=ctx.allow_wide_logs,
            )
            return json.dumps([item.model_dump(mode="json") for item in events])

        def patterns(ctx: WorkspaceContext, arguments: dict[str, object]) -> str:
            found = logs.patterns(
                query=str(arguments.get("query", "error")),
                start=_parse_time(arguments["start"]),
                end=_parse_time(arguments["end"]),
                allow_wide=ctx.allow_wide_logs,
            )
            return json.dumps([item.model_dump() for item in found])

        window = {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "start": {"type": "string"},
                "end": {"type": "string"},
                "service": {"type": "string"},
            },
            "required": ["start", "end"],
        }
        tools.append(Tool(spec("graylog_search", "Search logs.", window), search_logs))
        tools.append(
            Tool(spec("graylog_patterns", "Count repeated log messages.", window), patterns)
        )
    if errors is not None:

        def issues(ctx: WorkspaceContext, arguments: dict[str, object]) -> str:
            project = ctx.binding.get("sentry_project") or str(arguments.get("project", ""))
            found = errors.list_issues(project, str(arguments.get("query", "is:unresolved")))
            return json.dumps([item.model_dump() for item in found])

        def event(ctx: WorkspaceContext, arguments: dict[str, object]) -> str:
            _ = ctx
            return errors.get_latest_event(str(arguments["issue_id"])).model_dump_json()

        def releases(ctx: WorkspaceContext, arguments: dict[str, object]) -> str:
            project = ctx.binding.get("sentry_project") or str(arguments.get("project", ""))
            return json.dumps([item.model_dump() for item in errors.releases(project)])

        tools.extend(
            [
                Tool(
                    spec(
                        "sentry_list_issues",
                        "List issues.",
                        {
                            "type": "object",
                            "properties": {
                                "project": {"type": "string"},
                                "query": {"type": "string"},
                            },
                        },
                    ),
                    issues,
                ),
                Tool(
                    spec(
                        "sentry_get_issue",
                        "Read the latest event.",
                        {
                            "type": "object",
                            "properties": {"issue_id": {"type": "string"}},
                            "required": ["issue_id"],
                        },
                    ),
                    event,
                ),
                Tool(
                    spec(
                        "sentry_releases",
                        "Compare releases.",
                        {"type": "object", "properties": {"project": {"type": "string"}}},
                    ),
                    releases,
                ),
            ]
        )
    return tools
