"""Normalized monitoring records. Adapters fill these from vendor JSON."""

from __future__ import annotations

import re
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


_VARIABLE_PARTS = (
    (r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", "<uuid>"),
    (r"\b(?:0x)?[0-9a-f]{12,}\b", "<hex>"),
    (r"\d+", "#"),
)


_SYSLOG_HEAD = re.compile(r"^[A-Z][a-z]{2}\s+\d{1,2}\s+\d{2}:\d{2}:\d{2}\s+\S+\s+")


def log_pattern_key(message: str) -> str:
    """Group log lines that differ only by numbers, ids, timestamps, or the host that wrote them."""
    text = " ".join(_SYSLOG_HEAD.sub("", message.strip(), count=1).casefold().split())
    for pattern, replacement in _VARIABLE_PARTS:
        text = re.sub(pattern, replacement, text)
    return text[:300]
