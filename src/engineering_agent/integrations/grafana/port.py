"""Read-only metrics port. The first release accepts templated queries, not free-form PromQL."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from engineering_agent.domain.enums import MetricKind
from engineering_agent.domain.observability import (
    Annotation,
    DashboardDetail,
    DashboardSummary,
    MetricSeries,
)


class MetricsSource(Protocol):
    def search_dashboards(self, query: str) -> list[DashboardSummary]: ...

    def get_dashboard(self, uid: str) -> DashboardDetail: ...

    def query(
        self,
        *,
        datasource_uid: str,
        kind: MetricKind,
        metric: str,
        service: str,
        start: datetime,
        end: datetime,
    ) -> MetricSeries: ...

    def annotations(self, start: datetime, end: datetime) -> list[Annotation]: ...
