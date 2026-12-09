"""Plans and reports. Confirmed incident findings must cite tool executions."""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel, Field, model_validator

from engineering_agent.core.errors import PolicyError
from engineering_agent.domain.enums import Confidence, FindingCategory, Severity


class PlanStep(BaseModel):
    title: str
    tool_name: str | None = None
    arguments: dict[str, object] = Field(default_factory=dict)


class Plan(BaseModel):
    summary: str
    steps: list[PlanStep]


class Checkpoint(BaseModel):
    plan_version: int = 1
    next_step_index: int = 0
    loop_count: int = 0
    dropped_context: bool = False
    replanned: bool = False


class TaskReport(BaseModel):
    summary: str
    details: list[str] = Field(default_factory=list)


class ReviewFinding(BaseModel):
    severity: Severity
    category: FindingCategory
    summary: str
    file: str | None = None
    recommendation: str = ""


class ReviewReport(BaseModel):
    summary: str
    findings: list[ReviewFinding] = Field(default_factory=list)
    residual_risks: list[str] = Field(default_factory=list)
    test_gaps: list[str] = Field(default_factory=list)
    files_not_reviewed: list[str] = Field(default_factory=list)


class ConfirmedFinding(BaseModel):
    statement: str
    evidence_ids: list[UUID]


class Hypothesis(BaseModel):
    statement: str
    supporting_evidence_ids: list[UUID] = Field(default_factory=list)
    contradicting_evidence_ids: list[UUID] = Field(default_factory=list)
    confidence: Confidence = Confidence.low


class IncidentReport(BaseModel):
    symptom: str
    time_window: str
    confirmed_findings: list[ConfirmedFinding] = Field(default_factory=list)
    hypotheses: list[Hypothesis] = Field(default_factory=list)
    missing_data: list[str] = Field(default_factory=list)
    next_steps: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def confirmed_findings_cite_evidence(self) -> IncidentReport:
        for finding in self.confirmed_findings:
            if not finding.evidence_ids:
                raise ValueError("confirmed finding requires evidence ids")
        return self


class Handoff(BaseModel):
    from_role: str
    to_role: str
    question: str
    facts_with_evidence_ids: list[str] = Field(default_factory=list)


def validate_incident_evidence(report: IncidentReport, known_evidence_ids: set[UUID]) -> None:
    """A confirmed finding may cite only tool executions from this task and workspace."""
    for finding in report.confirmed_findings:
        if not finding.evidence_ids:
            raise PolicyError("confirmed finding requires evidence ids")
        unknown = [str(item) for item in finding.evidence_ids if item not in known_evidence_ids]
        if unknown:
            raise PolicyError("confirmed finding cites unknown evidence")
    for hypothesis in report.hypotheses:
        cited = hypothesis.supporting_evidence_ids + hypothesis.contradicting_evidence_ids
        unknown = [str(item) for item in cited if item not in known_evidence_ids]
        if unknown:
            raise PolicyError("hypothesis cites unknown evidence")
