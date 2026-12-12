"""Grafana HTTP adapter. Datasource uids are checked before a query is sent.

Tested against the Grafana HTTP API used by Grafana 11. Admin routes are refused.
The query tool builds PromQL from a fixed template. The model does not send PromQL.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import httpx

from engineering_agent.core.errors import EngineeringAgentError, PermissionDenied, PolicyError
from engineering_agent.domain.enums import MetricKind
from engineering_agent.domain.observability import (
    Annotation,
    DashboardDetail,
    DashboardPanel,
    DashboardSummary,
    MetricSample,
    MetricSeries,
)
from engineering_agent.integrations.http import send

TEMPLATES: dict[MetricKind, str] = {
    MetricKind.rate: 'sum(rate({metric}{{service="{service}"}}[5m]))',
    MetricKind.errors: 'sum(rate({metric}{{service="{service}",code=~"5.."}}[5m]))',
    MetricKind.latency: 'histogram_quantile(0.95, sum(rate({metric}_bucket{{service="{service}"}}[5m])) by (le))',
    MetricKind.cpu: 'avg(rate({metric}{{service="{service}"}}[5m]))',
    MetricKind.memory: 'avg({metric}{{service="{service}"}})',
    MetricKind.request_rate: 'sum(rate({metric}{{service="{service}"}}[5m]))',
}


class GrafanaClient:
    def __init__(
        self,
        *,
        token: str = "",
        username: str = "",
        password: str = "",
        base_url: str,
        datasource_allowlist: frozenset[str],
        client: httpx.Client | None = None,
        timeout: float = 60.0,
    ) -> None:
        self._allowlist = datasource_allowlist
        self._timeout = timeout
        headers = {"Accept": "application/json"}
        if token and not password:
            headers["Authorization"] = f"Bearer {token}"
        if client is None:
            self._client = httpx.Client(
                base_url=base_url.rstrip("/"),
                headers=headers,
                timeout=httpx.Timeout(timeout),
            )
        else:
            client.headers.update(headers)
            self._client = client
        if username and password:
            self._login(username, password)

    def _login(self, username: str, password: str) -> None:
        send(
            self._client,
            "POST",
            "/login",
            json={"user": username, "password": password},
            timeout=self._timeout,
            allow_post=True,
        )

    def list_datasources(self) -> list[str]:
        payload = send(self._client, "GET", "/api/datasources", timeout=self._timeout).json()
        return [str(item.get("uid") or "") for item in payload if item.get("uid")]

    def search_dashboards(self, query: str) -> list[DashboardSummary]:
        payload = send(
            self._client,
            "GET",
            "/api/search",
            params={"query": query, "type": "dash-db"},
            timeout=self._timeout,
        ).json()
        return [
            DashboardSummary(
                uid=str(item.get("uid") or ""),
                title=str(item.get("title") or ""),
                folder=str(item.get("folderTitle") or ""),
                url=str(item.get("url") or ""),
            )
            for item in payload
        ]

    def get_dashboard(self, uid: str) -> DashboardDetail:
        payload = send(
            self._client, "GET", f"/api/dashboards/uid/{uid}", timeout=self._timeout
        ).json()
        dashboard = payload.get("dashboard") or {}
        panels: list[DashboardPanel] = []
        for panel in dashboard.get("panels") or []:
            queries: list[str] = []
            for target in panel.get("targets") or []:
                if target.get("expr"):
                    queries.append(str(target["expr"]))
            panels.append(
                DashboardPanel(title=str(panel.get("title") or ""), query="; ".join(queries))
            )
        return DashboardDetail(uid=uid, title=str(dashboard.get("title") or uid), panels=panels)

    def query(
        self,
        *,
        datasource_uid: str,
        kind: MetricKind,
        metric: str,
        service: str,
        start: datetime,
        end: datetime,
    ) -> MetricSeries:
        if datasource_uid not in self._allowlist:
            raise PermissionDenied("datasource is not on the workspace allowlist")
        if any(token in metric or token in service for token in (" ", "{", "}", ";", "`")):
            raise PolicyError("metric and service must be plain identifiers")
        promql = TEMPLATES[kind].format(metric=metric, service=service)
        path = "/api/ds/query"
        body: dict[str, Any] = {
            "queries": [
                {
                    "refId": "A",
                    "datasource": {"uid": datasource_uid},
                    "expr": promql,
                    "intervalMs": 60000,
                    "maxDataPoints": 120,
                }
            ],
            "from": str(int(start.timestamp() * 1000)),
            "to": str(int(end.timestamp() * 1000)),
        }
        payload = send(
            self._client, "POST", path, json=body, timeout=self._timeout, allow_post=True
        ).json()
        samples: list[MetricSample] = []
        results = payload.get("results") or {}
        frame_result = results.get("A") or {}
        for frame in frame_result.get("frames") or []:
            values = (frame.get("data") or {}).get("values") or []
            if len(values) >= 2:
                for stamp, value in zip(values[0], values[1], strict=False):
                    samples.append(MetricSample(value=float(value)))
                    _ = stamp
        return MetricSeries(
            metric=metric, kind=kind, labels={"service": service}, samples=samples, query=promql
        )

    def annotations(self, start: datetime, end: datetime) -> list[Annotation]:
        payload = send(
            self._client,
            "GET",
            "/api/annotations",
            params={
                "from": str(int(start.timestamp() * 1000)),
                "to": str(int(end.timestamp() * 1000)),
            },
            timeout=self._timeout,
        ).json()
        return [
            Annotation(text=str(item.get("text") or ""), tags=list(item.get("tags") or []))
            for item in payload
        ]

    def alert_states(self) -> list[str]:
        try:
            payload = send(
                self._client,
                "GET",
                "/api/prometheus/grafana/api/v1/alerts",
                timeout=self._timeout,
            ).json()
        except EngineeringAgentError:
            return []
        data = payload.get("data") if isinstance(payload, dict) else None
        alerts = data.get("alerts") if isinstance(data, dict) else None
        if not isinstance(alerts, list):
            return []
        firing: list[str] = []
        for alert in alerts:
            if not isinstance(alert, dict) or str(alert.get("state") or "") != "firing":
                continue
            raw_labels = alert.get("labels")
            labels = raw_labels if isinstance(raw_labels, dict) else {}
            firing.append(str(labels.get("alertname") or alert.get("name") or "alert"))
        return firing
