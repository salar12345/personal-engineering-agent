"""Normalized monitoring records. Adapters fill these from vendor JSON."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field

from engineering_agent.domain.enums import MetricKind


class DashboardSummary(BaseModel):
    uid: str
    title: str
    folder: str = ""
    url: str = ""


class DashboardPanel(BaseModel):
    title: str
    query: str = ""


class DashboardDetail(BaseModel):
    uid: str
    title: str
    panels: list[DashboardPanel] = Field(default_factory=list)


class MetricSample(BaseModel):
    timestamp: datetime | None = None
    value: float


class MetricSeries(BaseModel):
    metric: str
    kind: MetricKind
    labels: dict[str, str] = Field(default_factory=dict)
    samples: list[MetricSample] = Field(default_factory=list)
    query: str = ""


class Annotation(BaseModel):
    time: datetime | None = None
    text: str
    tags: list[str] = Field(default_factory=list)


class LogEvent(BaseModel):
    timestamp: datetime | None = None
    source: str = ""
    level: str = ""
    message: str
    correlation: dict[str, str] = Field(default_factory=dict)


class LogPattern(BaseModel):
    message: str
    count: int


class ErrorIssue(BaseModel):
    id: str
    title: str
    culprit: str = ""
    count: int = 0
    first_seen: str = ""
    last_seen: str = ""
    project: str = ""


class StackFrame(BaseModel):
    filename: str = ""
    function: str = ""
    line_number: int | None = None
    context: str = ""


class ErrorEvent(BaseModel):
    issue_id: str
    title: str
    frames: list[StackFrame] = Field(default_factory=list)


class ReleaseStat(BaseModel):
    version: str
    issue_count: int = 0
