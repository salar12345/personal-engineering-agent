"""Plan, execute, checkpoint, and report. Vendor clients are not imported here."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Protocol
from uuid import UUID, uuid4

import structlog
from pydantic import BaseModel

from engineering_agent.core.errors import (
    ContextOverflow,
    InvalidPlan,
    PolicyError,
    RateLimited,
    WorkspaceInactive,
)
from engineering_agent.core.redaction import cap_text, redact_value
from engineering_agent.domain.enums import (
    ApprovalStatus,
    Permission,
    Role,
    TaskStatus,
    WorkspaceStatus,
)
from engineering_agent.domain.llm import LLMResult, Message, ToolSpec
from engineering_agent.domain.policy import ensure_model_storage_allowed, require_permission
from engineering_agent.domain.profiles import PROFILES
from engineering_agent.domain.records import ApprovalRecord, TaskRecord, WorkspaceView
from engineering_agent.domain.reports import (
    Handoff,
    IncidentReport,
    Plan,
    PlanStep,
    ReviewReport,
    TaskReport,
    validate_incident_evidence,
)
from engineering_agent.llm.port import LLMPort
from engineering_agent.orchestration.store import TaskStore
from engineering_agent.tools.port import Tool, WorkspaceContext

log = structlog.get_logger()

REPORTS: dict[str, type[BaseModel]] = {
    "TaskReport": TaskReport,
    "ReviewReport": ReviewReport,
    "IncidentReport": IncidentReport,
}


class Retriever(Protocol):
    def search(self, workspace_id: UUID, query: str, limit: int = 5) -> list[str]: ...


class RunLimits:
    def __init__(self, max_model_turns: int = 12, max_tool_calls: int = 8) -> None:
        self.max_model_turns = max_model_turns
        self.max_tool_calls = max_tool_calls
        self.approval_ttl = timedelta(minutes=60)
        self.memory_chars = 32_000


def child_messages(handoff: Handoff, child_role: Role) -> list[Message]:
    """A child role sees the handoff, not the parent's raw tool payloads."""
    profile = PROFILES[child_role]
    facts = "\n".join(handoff.facts_with_evidence_ids)
    return [
        Message(role="system", content=profile.system_prompt),
        Message(role="user", content=f"{handoff.question}\nFacts:\n{facts}"),
    ]


def approval_summary(tool_name: str, arguments: dict[str, object]) -> str:
    if tool_name in {"publish_review_comment", "open_change_request"}:
        return str(arguments.get("body", ""))
    redacted = redact_value(arguments)
    return str(redacted)


class Runner:
    def __init__(
        self,
        *,
        store: TaskStore,
        llm: LLMPort,
        tools: Sequence[Tool],
        clock: Callable[[], datetime] | None = None,
        retriever: Retriever | None = None,
        limits: RunLimits | None = None,
    ) -> None:
        self.store = store
        self.llm = llm
        self.tools = {tool.name: tool for tool in tools}
        self.clock = clock or (lambda: datetime.now(UTC))
        self.retriever = retriever
        self.limits = limits or RunLimits()
        self.tool_calls = 0
        self.model_turns = 0

    def run(self, task: TaskRecord, workspace: WorkspaceView) -> TaskRecord:
        if workspace.status != WorkspaceStatus.active:
            raise WorkspaceInactive("workspace is inactive")
        if task.workspace_id != workspace.id:
            raise PolicyError("task workspace does not match")
        ensure_model_storage_allowed(
            kind=workspace.kind,
            allow_storage=workspace.allow_server_side_llm_storage,
            model=task.model_snapshot,
        )
        if task.status in {TaskStatus.completed, TaskStatus.cancelled, TaskStatus.failed}:
            return task
        if task.status == TaskStatus.blocked:
            return task
        if task.status == TaskStatus.queued and self.store.other_running(task.id) >= 1:
            return task
        self.store.add_job(task)
        if task.plan is None:
            self._plan(task, workspace)
            if task.status in {TaskStatus.failed, TaskStatus.blocked}:
                return task
        if task.status == TaskStatus.awaiting_approval:
            self._execute(task, workspace)
            return self.store.get(workspace.id, task.id)
        task.status = TaskStatus.running
        self.store.save(task)
        self._execute(task, workspace)
        return self.store.get(workspace.id, task.id)

    def _plan(self, task: TaskRecord, workspace: WorkspaceView) -> None:
        task.status = TaskStatus.planning
        self.store.save(task)
        result = self._complete(task, workspace, Plan)
        if result is None:
            return
        if not result.parsed:
            self._fail(task, "InvalidPlan")
            raise InvalidPlan("planner did not return a plan")
        plan = Plan.model_validate(result.parsed)
        for step in plan.steps:
            if step.tool_name and step.tool_name not in self.tools:
                self._fail(task, "InvalidPlan")
                raise InvalidPlan(f"tool {step.tool_name} is not available")
        task.plan = plan
        task.checkpoint.next_step_index = 0
        task.checkpoint.loop_count = 1
        task.status = TaskStatus.running
        self.store.save(task)

    def _execute(self, task: TaskRecord, workspace: WorkspaceView) -> None:
        if task.plan is None:
            return
        while task.checkpoint.next_step_index < len(task.plan.steps):
            index = task.checkpoint.next_step_index
            step = task.plan.steps[index]
            if not step.tool_name:
                task.checkpoint.next_step_index += 1
                self.store.save(task)
                continue
            outcome = self._run_tool(task, workspace, index, step.tool_name, dict(step.arguments))
            if outcome == "stop":
                return
            if outcome == "replan":
                if task.status == TaskStatus.failed:
                    return
                continue
            task.checkpoint.next_step_index += 1
            task.checkpoint.loop_count += 1
            self.store.save(task)
        self._report(task, workspace)

    def _run_tool(
        self,
        task: TaskRecord,
        workspace: WorkspaceView,
        index: int,
        tool_name: str,
        arguments: dict[str, object],
    ) -> str:
        tool = self.tools[tool_name]
        profile = PROFILES[task.role]
        require_permission(workspace.permission_ceiling, tool.permission)
        require_permission(profile.permission_ceiling, tool.permission)
        if tool.permission != Permission.read:
            approval = self.store.latest_approval(workspace.id, task.id, index)
            now = self.clock()
            if approval is None:
                self.store.add_approval(
                    ApprovalRecord(
                        id=uuid4(),
                        workspace_id=workspace.id,
                        task_id=task.id,
                        step_index=index,
                        tool_name=tool_name,
                        permission=tool.permission,
                        summary=approval_summary(tool_name, arguments),
                        arguments=dict(redact_value(arguments)),
                        status=ApprovalStatus.pending,
                        expires_at=now + self.limits.approval_ttl,
                    )
                )
                task.status = TaskStatus.awaiting_approval
                self.store.save(task)
                return "stop"
            if approval.status == ApprovalStatus.pending and approval.expires_at < now:
                self.store.decide_approval(workspace.id, approval.id, ApprovalStatus.expired, now)
                task.status = TaskStatus.cancelled
                self.store.save(task)
                return "stop"
            if approval.status == ApprovalStatus.pending:
                task.status = TaskStatus.awaiting_approval
                self.store.save(task)
                return "stop"
            if approval.status != ApprovalStatus.approved:
                task.status = TaskStatus.cancelled
                self.store.save(task)
                return "stop"
            if (
                tool_name == "publish_review_comment"
                and str(arguments.get("body", "")) != approval.summary
            ):
                raise PolicyError("comment body does not match the approved text")
        existing = self.store.find_tool_execution(workspace.id, task.id, index)
        if existing is not None:
            return "skip"
        if self.tool_calls >= self.limits.max_tool_calls:
            self._fail(task, "ToolBudget")
            return "stop"
        ctx = WorkspaceContext(
            workspace_id=workspace.id,
            data_dir=str(task.binding.get("data_dir", "")),
            binding=task.binding,
            allow_wide_logs=task.binding.get("allow_wide_logs") == "true",
        )
        try:
            raw = tool.execute(ctx, arguments)
        except Exception as exc:
            if not task.checkpoint.replanned:
                task.checkpoint.replanned = True
                self._replan(task, workspace, f"{type(exc).__name__}: {exc}")
                return "replan"
            self._fail(task, type(exc).__name__)
            return "stop"
        text = cap_text(str(redact_value(raw)), workspace.max_tool_result_bytes)
        log.info("tool_result", tool=tool_name, result=text)
        self.store.add_tool_execution(
            task=task,
            step_index=index,
            tool_name=tool_name,
            permission=tool.permission,
            arguments=dict(redact_value(arguments)),
            result={"text": text},
            success=True,
            approved_at=self.clock() if tool.permission != Permission.read else None,
        )
        self.tool_calls += 1
        return "ok"

    def _replan(self, task: TaskRecord, workspace: WorkspaceView, observation: str) -> None:
        task.request = task.request + "\nTool error:\n" + observation
        result = self._complete(task, workspace, Plan)
        if result is None or not result.parsed:
            self._fail(task, "InvalidPlan")
            return
        plan = Plan.model_validate(result.parsed)
        for step in plan.steps:
            if step.tool_name and step.tool_name not in self.tools:
                self._fail(task, "InvalidPlan")
                return
        task.plan = plan
        task.checkpoint.next_step_index = 0
        self.store.save(task)

    def _report(self, task: TaskRecord, workspace: WorkspaceView) -> None:
        profile = PROFILES[task.role]
        model_cls = REPORTS[profile.output_schema_name]
        result = self._complete(task, workspace, model_cls)
        if result is None:
            return
        if result.tool_calls and task.plan is not None:
            for call in result.tool_calls:
                if call.name not in self.tools:
                    self._fail(task, "InvalidPlan")
                    return
                task.plan.steps.append(
                    PlanStep(title=call.name, tool_name=call.name, arguments=dict(call.arguments))
                )
            self.store.save(task)
            self._execute(task, workspace)
            return
        if not result.parsed:
            self._fail(task, "InvalidReport")
            return
        try:
            if model_cls is IncidentReport:
                report = IncidentReport.model_validate(result.parsed)
                validate_incident_evidence(
                    report, self.store.list_tool_execution_ids(workspace.id, task.id)
                )
                task.report = report.model_dump(mode="json")
            else:
                task.report = model_cls.model_validate(result.parsed).model_dump(mode="json")
        except (PolicyError, ValueError):
            self._fail(task, "PolicyError")
            return
        task.status = TaskStatus.completed
        self.store.save(task)

    def _complete(
        self,
        task: TaskRecord,
        workspace: WorkspaceView,
        response_model: type[BaseModel],
    ) -> LLMResult | None:
        if self.model_turns >= self.limits.max_model_turns:
            self._fail(task, "TurnBudget")
            return None
        specs = [tool.spec for tool in self.tools.values()]
        try:
            result = self.llm.complete(
                model=task.model_snapshot,
                messages=self._messages(
                    task, workspace, drop_oldest=task.checkpoint.dropped_context
                ),
                tools=specs,
                response_model=response_model,
                timeout_s=60,
            )
        except ContextOverflow:
            if task.checkpoint.dropped_context:
                self._fail(task, "ContextOverflow")
                return None
            task.checkpoint.dropped_context = True
            self.store.save(task)
            return self._complete(task, workspace, response_model)
        except RateLimited:
            task.status = TaskStatus.blocked
            task.error_class = "RateLimited"
            self.store.save(task)
            return None
        self.model_turns += 1
        return result

    def _messages(
        self, task: TaskRecord, workspace: WorkspaceView, *, drop_oldest: bool
    ) -> list[Message]:
        profile = PROFILES[task.role]
        messages = [Message(role="system", content=profile.system_prompt)]
        if self.retriever is not None:
            hits = self.retriever.search(workspace.id, task.request)
            if hits:
                memory = "\n".join(hits)[: self.limits.memory_chars]
                messages.append(Message(role="system", content="Knowledge:\n" + memory))
        messages.append(Message(role="user", content=task.request))
        results = self.store.list_tool_results(workspace.id, task.id)
        if drop_oldest and len(results) > 1:
            results = results[len(results) // 2 :]
        for record in results:
            text = str(record.result_redacted.get("text", ""))
            messages.append(
                Message(role="tool", content=text, untrusted=True, tool_call_id=str(record.id))
            )
        return messages

    def _fail(self, task: TaskRecord, error_class: str) -> None:
        task.status = TaskStatus.failed
        task.error_class = error_class
        self.store.save(task)


def tool_specs(tools: Sequence[Tool]) -> list[ToolSpec]:
    return [tool.spec for tool in tools]
