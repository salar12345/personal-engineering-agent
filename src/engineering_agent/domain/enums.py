"""Enums shared by the domain. Persistence stores the same string values."""

from __future__ import annotations

from enum import StrEnum


class WorkspaceKind(StrEnum):
    personal = "personal"
    company = "company"


class WorkspaceStatus(StrEnum):
    active = "active"
    inactive = "inactive"


class Permission(StrEnum):
    read = "read"
    write = "write"
    admin = "admin"


PERMISSION_RANK = {Permission.read: 1, Permission.write: 2, Permission.admin: 3}


class Role(StrEnum):
    orchestrator = "orchestrator"
    engineer = "engineer"
    lead = "lead"
    reviewer = "reviewer"
    devops = "devops"
    embedding = "embedding"


class TaskStatus(StrEnum):
    queued = "queued"
    planning = "planning"
    running = "running"
    awaiting_approval = "awaiting_approval"
    blocked = "blocked"
    completed = "completed"
    failed = "failed"
    cancelled = "cancelled"


class StepKind(StrEnum):
    plan = "plan"
    llm = "llm"
    tool = "tool"
    approval = "approval"
    report = "report"


class StepStatus(StrEnum):
    pending = "pending"
    running = "running"
    succeeded = "succeeded"
    failed = "failed"
    skipped = "skipped"


class ApprovalStatus(StrEnum):
    pending = "pending"
    approved = "approved"
    rejected = "rejected"
    expired = "expired"


class SecretPurpose(StrEnum):
    llm = "llm"
    github = "github"
    gitlab = "gitlab"
    grafana = "grafana"
    graylog = "graylog"
    sentry = "sentry"
    jira = "jira"
    brain = "brain"


class IntegrationKind(StrEnum):
    github = "github"
    gitlab = "gitlab"
    grafana = "grafana"
    graylog = "graylog"
    sentry = "sentry"
    jira = "jira"
    mcp = "mcp"


class KnowledgeScope(StrEnum):
    personal = "personal"
    workspace = "workspace"


class WireProtocol(StrEnum):
    xai_responses = "xai_responses"
    openai_chat_completions = "openai_chat_completions"


class ToolCalling(StrEnum):
    native = "native"
    none = "none"


class StructuredOutput(StrEnum):
    json_schema = "json_schema"
    json_object = "json_object"
    none = "none"


class JobStatus(StrEnum):
    queued = "queued"
    locked = "locked"
    done = "done"
    failed = "failed"


class FindingCategory(StrEnum):
    bug = "bug"
    security = "security"
    performance = "performance"
    data = "data"
    tests = "tests"
    compatibility = "compatibility"
    style = "style"


class Severity(StrEnum):
    info = "info"
    low = "low"
    medium = "medium"
    high = "high"
    critical = "critical"


class Confidence(StrEnum):
    low = "low"
    medium = "medium"
    high = "high"


class MetricKind(StrEnum):
    rate = "rate"
    errors = "errors"
    latency = "latency"
    cpu = "cpu"
    memory = "memory"
    request_rate = "request_rate"
