"""Composition root. This is the only module that chooses concrete adapters."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, TypeVar
from uuid import UUID, uuid4

from fastapi import FastAPI
from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from engineering_agent.api.app import Runtime, create_app
from engineering_agent.application.browser_chat import BrowserChat
from engineering_agent.application.chat import ChatSession, chat_prompt
from engineering_agent.application.commands import CommandRunner
from engineering_agent.application.incident_actions import (
    IncidentWorkbench,
    RepoTarget,
    pick_repository,
)
from engineering_agent.application.knowledge import HashEmbedder
from engineering_agent.application.services import (
    KnowledgeService,
    RetentionService,
    SecretService,
    WorkspaceService,
)
from engineering_agent.core.config import Settings, load_settings
from engineering_agent.core.errors import (
    EngineeringAgentError,
    IntegrationAuthError,
    IntegrationError,
    InvalidRequest,
    NotFound,
    PolicyError,
    SecretNotFound,
)
from engineering_agent.core.files import (
    load_or_create_api_token,
    load_or_create_master_key,
    read_active_workspace,
)
from engineering_agent.core.logging import configure_logging
from engineering_agent.domain.enums import (
    ApprovalStatus,
    IntegrationKind,
    JobStatus,
    Permission,
    Role,
    SecretPurpose,
    TaskStatus,
    WireProtocol,
)
from engineering_agent.domain.llm import LLMResult, Message, ModelRef
from engineering_agent.domain.monitoring import MAX_ATTEMPTS, monitoring_slot
from engineering_agent.domain.policy import ensure_model_storage_allowed, permission_allows
from engineering_agent.domain.profiles import PROFILES
from engineering_agent.domain.records import TaskRecord, WorkspaceView
from engineering_agent.domain.reports import IncidentReport, validate_incident_evidence
from engineering_agent.integrations.git.github import GitHubClient
from engineering_agent.integrations.git.gitlab import GitLabClient
from engineering_agent.integrations.git.gitlab_login import gitlab_sign_in
from engineering_agent.integrations.git.port import GitHosting
from engineering_agent.integrations.grafana.client import GrafanaClient
from engineering_agent.integrations.graylog.client import GraylogClient
from engineering_agent.integrations.jira.client import JiraClient
from engineering_agent.integrations.mcp.client import McpClient
from engineering_agent.integrations.sentry.client import SentryClient
from engineering_agent.llm.catalog import CATALOG
from engineering_agent.llm.openai_chat import OpenAIChatAdapter
from engineering_agent.llm.port import LLMPort
from engineering_agent.llm.xai_responses import XAIResponsesAdapter
from engineering_agent.orchestration.runner import Runner
from engineering_agent.persistence.orm import ProviderRow, UserRow
from engineering_agent.persistence.repositories.monitoring import MonitorRepository
from engineering_agent.persistence.repositories.tasks import SqlTaskStore
from engineering_agent.persistence.session import make_engine, make_session_factory, unit_of_work
from engineering_agent.secrets.cipher import Cipher
from engineering_agent.tools.brain import brain_tools
from engineering_agent.tools.fixtures import fixture_tools
from engineering_agent.tools.git_tools import git_tools
from engineering_agent.tools.jira_tools import jira_tools
from engineering_agent.tools.observability import observability_tools
from engineering_agent.tools.port import Tool, WorkspaceContext
from engineering_agent.tools.registry import select_tools
from engineering_agent.tools.repo_tools import REPO_EDIT, repo_tools
from engineering_agent.tools.teams_tools import teams_tools
from engineering_agent.tools.worktree import worktree_tools
from engineering_agent.worker.loop import claim_next, reclaim_stale

LOCAL_USER = UUID("00000000-0000-4000-8000-000000000001")
_ClientT = TypeVar("_ClientT")


def optional_integration(
    label: str, factory: Callable[[], _ClientT]
) -> tuple[_ClientT | None, str | None]:
    """Skip one saved login that the vendor rejects so the chat can still start."""
    try:
        return factory(), None
    except (IntegrationAuthError, IntegrationError):
        return None, (
            f"{label} rejected the saved login. Those tools are off until you connect again."
        )


@dataclass
class AppContext:
    settings: Settings
    cipher: Cipher
    token: str
    workspaces: WorkspaceService
    secrets: SecretService
    knowledge: KnowledgeService
    retention: RetentionService
    tasks: SqlTaskStore
    session_factory: sessionmaker[Session]


def seed(session: Session) -> None:
    if session.get(UserRow, LOCAL_USER) is None:
        session.add(UserRow(id=LOCAL_USER, display_name="local operator"))
    providers: dict[str, UUID] = {}
    for model in CATALOG:
        if model.provider not in providers:
            existing = session.scalars(
                select(ProviderRow).where(ProviderRow.key == model.provider)
            ).first()
            if existing is None:
                provider_id = uuid4()
                session.add(ProviderRow(id=provider_id, key=model.provider))
                providers[model.provider] = provider_id
            else:
                providers[model.provider] = existing.id
        session.execute(
            text(
                """
                INSERT INTO llm_models (
                  id, provider_id, model_key, wire_protocol, tool_calling, structured_output,
                  vision, reasoning, parallel_tool_calls, requires_server_state,
                  context_window, max_output_tokens, base_url
                ) VALUES (
                  :id, :provider_id, :model_key, :wire_protocol, :tool_calling, :structured_output,
                  :vision, :reasoning, :parallel_tool_calls, :requires_server_state,
                  :context_window, :max_output_tokens, :base_url
                )
                ON CONFLICT (provider_id, model_key) DO NOTHING
                """
            ),
            {
                "id": model.id,
                "provider_id": providers[model.provider],
                "model_key": model.model_key,
                "wire_protocol": model.wire_protocol.value,
                "tool_calling": model.capabilities.tool_calling.value,
                "structured_output": model.capabilities.structured_output.value,
                "vision": model.capabilities.vision,
                "reasoning": model.capabilities.reasoning,
                "parallel_tool_calls": model.capabilities.parallel_tool_calls,
                "requires_server_state": model.capabilities.requires_server_state,
                "context_window": model.capabilities.context_window,
                "max_output_tokens": model.capabilities.max_output_tokens,
                "base_url": model.base_url,
            },
        )
    for role, profile in PROFILES.items():
        session.execute(
            text(
                """
                INSERT INTO agent_profiles (role, version, system_prompt, tool_allowlist, output_schema_name, permission_ceiling)
                VALUES (:role, :version, :system_prompt, CAST(:tools AS jsonb), :schema_name, :ceiling)
                ON CONFLICT (role) DO UPDATE
                SET version = EXCLUDED.version,
                    system_prompt = EXCLUDED.system_prompt,
                    tool_allowlist = EXCLUDED.tool_allowlist,
                    output_schema_name = EXCLUDED.output_schema_name,
                    permission_ceiling = EXCLUDED.permission_ceiling
                """
            ),
            {
                "role": role.value,
                "version": profile.version,
                "system_prompt": profile.system_prompt,
                "tools": json.dumps(profile.tool_allowlist + profile.write_tools),
                "schema_name": profile.output_schema_name,
                "ceiling": profile.permission_ceiling.value,
            },
        )


def build_context(settings: Settings | None = None) -> AppContext:
    settings = settings or load_settings()
    settings.paths.ensure()
    configure_logging(settings.log_level, settings.paths.log_dir)
    cipher = Cipher(load_or_create_master_key(settings.paths.master_key))
    token = load_or_create_api_token(settings.paths.api_token)
    engine = make_engine(settings.database_url)
    factory = make_session_factory(engine)
    with unit_of_work(factory, operator=True) as session:
        seed(session)
    return AppContext(
        settings=settings,
        cipher=cipher,
        token=token,
        workspaces=WorkspaceService(factory, settings.paths, LOCAL_USER),
        secrets=SecretService(factory, cipher, LOCAL_USER),
        knowledge=KnowledgeService(factory, settings.paths, HashEmbedder()),
        retention=RetentionService(factory),
        tasks=SqlTaskStore(factory),
        session_factory=factory,
    )


def build_api(settings: Settings | None = None) -> FastAPI:
    try:
        context = build_context(settings)
    except Exception:
        resolved = settings or load_settings()
        token = "missing"
        if resolved.paths.api_token.exists():
            token = resolved.paths.api_token.read_text(encoding="utf-8").strip() or token
        return create_app(Runtime(settings=resolved, token=token))
    teams_status, teams_watching = _start_teams(context)
    monitor = _start_monitor(context)
    return create_app(
        Runtime(
            settings=context.settings,
            token=context.token,
            chat=_browser_chat(context),
            finish_git=lambda otp: _finish_git(context, otp),
            teams_status=teams_status,
            teams_watching=teams_watching,
            monitor=monitor,
            incident_actions=_start_incident_actions(context),
        )
    )


def command_runner() -> CommandRunner:
    return CommandRunner()


def _teams_mailbox(context: AppContext, workspace_id: UUID) -> tuple[Any, str | None]:
    from engineering_agent.teams_loop import open_mailbox

    try:
        secret = context.secrets.reveal(workspace_id, "teams")
    except SecretNotFound:
        secret = ""
    if not secret:
        from engineering_agent.integrations.teams.chrome_ui import ChromeTeams

        return (
            ChromeTeams(context.settings.paths.state_dir / "teams-chrome"),
            "Teams messages are sent through the Chrome window on this computer.",
        )

    def save(updated: str) -> None:
        context.secrets.set_secret(workspace_id, "teams", updated)

    try:
        return open_mailbox(secret, save), None
    except IntegrationAuthError:
        return None, "Teams rejected the saved login. Open /teams to connect again."


_TEAMS_REPLY_PROMPT = (
    "You are غلام replying in a private Microsoft Teams chat. "
    "The text you write is sent to the colleague. "
    "Write the entire reply in Persian. "
    "Answer the latest colleague message directly and correctly. "
    "A greeting gets a short Persian greeting. A question gets the answer to that question. "
    "Use read tools only when the message needs a fact from Jira, git, Grafana, Graylog, or "
    "company knowledge. Do not guess. If the fact is unavailable, say so in Persian. "
    "Do not introduce yourself. Do not mention tools. Do not write a report to the operator. "
    "Output only the Persian reply."
)
_TEAMS_FINAL = (
    "Stop calling tools. Using only the facts already gathered, write the Persian reply "
    "to the colleague's latest message. Output only that reply."
)
_PERSIAN_REWRITE = "این پاسخ را کامل به فارسی بازنویسی کن و فقط همان پاسخ را بنویس."


def mostly_persian(text: str) -> bool:
    arabic = sum(1 for char in text if "\u0600" <= char <= "\u06ff")
    latin = sum(1 for char in text if ("A" <= char <= "Z") or ("a" <= char <= "z"))
    return arabic > 0 and arabic >= latin


def persian_reply(reply: str, rewrite: Callable[[str], str]) -> str:
    cleaned = reply.strip()
    if mostly_persian(cleaned):
        return cleaned
    revised = rewrite(_PERSIAN_REWRITE).strip()
    return revised or cleaned


def _reject_unattended(_name: str, _arguments: dict[str, object]) -> bool:
    return False


def _start_teams(
    context: AppContext,
) -> tuple[Callable[[], dict[str, object]], Callable[[bool], dict[str, object]]]:
    from engineering_agent.teams_loop import start_teams

    def load_secret() -> str | None:
        raw_id = read_active_workspace(context.settings.paths.active_workspace_file)
        if raw_id is None:
            return None
        try:
            secret = context.secrets.reveal(UUID(raw_id), "teams")
        except SecretNotFound:
            return None
        return secret or None

    def save_secret(secret: str) -> None:
        raw_id = read_active_workspace(context.settings.paths.active_workspace_file)
        if raw_id is None:
            raise NotFound("no active workspace")
        context.secrets.set_secret(UUID(raw_id), "teams", secret)

    def answer(text: str) -> str:
        raw_id = read_active_workspace(context.settings.paths.active_workspace_file)
        if raw_id is None:
            raise NotFound("no active workspace")
        workspace = context.workspaces.require_active(UUID(raw_id))
        session, _notices = build_chat(
            context,
            workspace,
            Role.engineer,
            _reject_unattended,
            system_prompt=_TEAMS_REPLY_PROMPT,
            final_instruction=_TEAMS_FINAL,
            omit_tools=("teams_send_message",),
        )
        reply = session.say(text)
        return persian_reply(reply, session.revise)

    return start_teams(
        load_secret=load_secret,
        save_secret=save_secret,
        answer=answer,
        state_path=context.settings.paths.state_dir / "teams-state.json",
    )


def assign_model(context: AppContext, workspace_id: UUID, role: Role, model: ModelRef) -> None:
    if model.id is None:
        raise NotFound("model has no catalog id")
    workspace = context.workspaces.get(workspace_id)
    ensure_model_storage_allowed(
        kind=workspace.kind,
        allow_storage=workspace.allow_server_side_llm_storage,
        model=model,
    )
    with unit_of_work(context.session_factory, workspace_id=workspace_id) as session:
        session.execute(
            text(
                """
                INSERT INTO workspace_model_assignments (id, workspace_id, role, model_id)
                VALUES (:id, :workspace_id, :role, :model_id)
                ON CONFLICT (workspace_id, role) DO UPDATE SET model_id = EXCLUDED.model_id
                """
            ),
            {
                "id": uuid4(),
                "workspace_id": workspace_id,
                "role": role.value,
                "model_id": model.id,
            },
        )


def assigned_model(context: AppContext, workspace_id: UUID, role: Role) -> ModelRef:
    with unit_of_work(context.session_factory, workspace_id=workspace_id) as session:
        model_id = session.execute(
            text(
                """
                SELECT model_id FROM workspace_model_assignments
                WHERE workspace_id = :workspace_id AND role = :role
                """
            ),
            {"workspace_id": workspace_id, "role": role.value},
        ).scalar_one_or_none()
    if model_id is None:
        raise NotFound("no model assigned for this role")
    for model in CATALOG:
        if model.id == model_id:
            return model
    raise NotFound("assigned model is not in the catalog")


def build_llm(context: AppContext, workspace_id: UUID, model: ModelRef) -> LLMPort:
    api_key = context.secrets.reveal(workspace_id, SecretPurpose.llm.value)
    if model.wire_protocol == WireProtocol.xai_responses:
        return XAIResponsesAdapter(api_key=api_key, base_url=model.base_url)
    if model.wire_protocol == WireProtocol.openai_chat_completions:
        return OpenAIChatAdapter(api_key=api_key, base_url=model.base_url)
    raise InvalidRequest(f"unsupported wire protocol {model.wire_protocol.value}")


def ping_model(context: AppContext, workspace_id: UUID, role: Role) -> LLMResult:
    model = assigned_model(context, workspace_id, role)
    return build_llm(context, workspace_id, model).complete(
        model=model,
        messages=[Message(role="user", content="Reply with the single word pong.")],
        tools=[],
        response_model=None,
        timeout_s=60,
    )


def allow_repository(
    context: AppContext,
    workspace_id: UUID,
    *,
    kind: str,
    name: str,
    base_url: str,
    external_id: str,
    clone_url: str | None = None,
) -> None:
    IntegrationKind(kind)
    with unit_of_work(context.session_factory, workspace_id=workspace_id) as session:
        integration_id = session.execute(
            text(
                """
                INSERT INTO integrations (id, workspace_id, kind, name, base_url, status)
                VALUES (:id, :workspace_id, :kind, :name, :base_url, 'active')
                ON CONFLICT (workspace_id, kind, name)
                DO UPDATE SET base_url = EXCLUDED.base_url, status = 'active'
                RETURNING id
                """
            ),
            {
                "id": uuid4(),
                "workspace_id": workspace_id,
                "kind": kind,
                "name": name,
                "base_url": base_url,
            },
        ).scalar_one()
        session.execute(
            text(
                """
                INSERT INTO repository_allowances (
                  id, workspace_id, integration_id, external_id, name, clone_url
                ) VALUES (
                  :id, :workspace_id, :integration_id, :external_id, :external_id, :clone_url
                )
                ON CONFLICT (integration_id, external_id)
                DO UPDATE SET enabled = true, clone_url = EXCLUDED.clone_url
                """
            ),
            {
                "id": uuid4(),
                "workspace_id": workspace_id,
                "integration_id": integration_id,
                "external_id": external_id,
                "clone_url": clone_url,
            },
        )


def list_repositories(context: AppContext, workspace_id: UUID) -> list[tuple[str, str, str, bool]]:
    with unit_of_work(context.session_factory, workspace_id=workspace_id) as session:
        rows = session.execute(
            text(
                """
                SELECT integrations.kind, integrations.name, allowances.external_id, allowances.enabled
                FROM repository_allowances AS allowances
                JOIN integrations ON integrations.id = allowances.integration_id
                WHERE allowances.workspace_id = :workspace_id
                ORDER BY integrations.kind, allowances.external_id
                """
            ),
            {"workspace_id": workspace_id},
        ).all()
    return [
        (str(kind), str(name), str(external_id), bool(enabled))
        for kind, name, external_id, enabled in rows
    ]


def start_task(
    context: AppContext,
    workspace: WorkspaceView,
    role: Role,
    request: str,
    binding: dict[str, str] | None = None,
) -> TaskRecord:
    model = assigned_model(context, workspace.id, role)
    stored = dict(binding or {})
    stored.setdefault("data_dir", str(context.settings.paths.workspace_dir(str(workspace.id))))
    task = TaskRecord(
        id=uuid4(),
        workspace_id=workspace.id,
        role=role,
        title=request[:80],
        request=request,
        status=TaskStatus.queued,
        model_snapshot=model,
        binding=stored,
    )
    context.tasks.add(task)
    return _runner(context, workspace, task).run(task, workspace)


def resume_task(context: AppContext, workspace: WorkspaceView, task_id: UUID) -> TaskRecord:
    task = context.tasks.get(workspace.id, task_id)
    return _runner(context, workspace, task).run(task, workspace)


def decide_task(
    context: AppContext, workspace: WorkspaceView, approval_id: UUID, *, approved: bool
) -> TaskRecord:
    status = ApprovalStatus.approved if approved else ApprovalStatus.rejected
    approval = context.tasks.decide_approval(workspace.id, approval_id, status, datetime.now(UTC))
    return resume_task(context, workspace, approval.task_id)


def start_review(
    context: AppContext,
    workspace: WorkspaceView,
    *,
    integration: str,
    repository: str,
    change_request: str,
    request: str,
) -> TaskRecord:
    binding = {
        "repository_id": repository,
        "change_request_id": change_request,
        "git_integration": integration,
        "repo_name": repository.split("/")[-1],
        "source_branch": "",
        "target_branch": "",
    }
    return start_task(context, workspace, Role.reviewer, request, binding)


def worker_once(context: AppContext) -> bool:
    reclaim_stale(context.session_factory)
    with unit_of_work(context.session_factory, operator=True) as session:
        task_id = claim_next(session)
    if task_id is None:
        return False
    with unit_of_work(context.session_factory, operator=True) as session:
        workspace_id = session.execute(
            text("SELECT task_workspace(:task)"), {"task": task_id}
        ).scalar_one()
    workspace = context.workspaces.get(UUID(str(workspace_id)))
    try:
        task = resume_task(context, workspace, task_id)
        job_status = JobStatus.failed if task.status == TaskStatus.failed else JobStatus.done
    except Exception:
        job_status = JobStatus.failed
    with unit_of_work(context.session_factory, workspace_id=workspace.id) as session:
        session.execute(
            text("UPDATE jobs SET status = :status, locked_at = NULL WHERE task_id = :task_id"),
            {"status": job_status.value, "task_id": task_id},
        )
    return True


def monitor_tick(context: AppContext) -> int:
    from engineering_agent.persistence.repositories.monitoring import MonitorRepository

    now = datetime.now(UTC)
    repository = MonitorRepository()
    with unit_of_work(context.session_factory, operator=True) as session:
        repository.reclaim(session, now - timedelta(minutes=15))
    enqueued = 0
    for workspace in context.workspaces.list_workspaces():
        if workspace.status.value != "active":
            continue
        with unit_of_work(context.session_factory, workspace_id=workspace.id) as session:
            schedule = repository.ensure_schedule(session, workspace.id, now)
            due = schedule.next_due_at
            if not schedule.enabled or (due is not None and due > now):
                continue
            slot = monitoring_slot(now, schedule.timezone, schedule.interval_seconds)
            run_id = repository.enqueue(session, workspace.id, slot, now)
            repository.set_next_due(
                session, workspace.id, slot + timedelta(seconds=schedule.interval_seconds)
            )
            if run_id is not None:
                enqueued += 1
    return enqueued


def monitor_once(context: AppContext) -> bool:
    from engineering_agent.persistence.repositories.monitoring import MonitorRepository

    repository = MonitorRepository()
    with unit_of_work(context.session_factory, operator=True) as session:
        run_id = repository.claim(session)
        workspace_id = repository.run_workspace(session, run_id) if run_id else None
    if run_id is None or workspace_id is None:
        return False
    execute_monitor_run(context, workspace_id, run_id)
    return True


def execute_monitor_run(context: AppContext, workspace_id: UUID, run_id: UUID) -> None:
    from engineering_agent.application.monitoring import apply_incidents, gather, record_findings
    from engineering_agent.persistence.repositories.monitoring import MonitorRepository

    workspace = context.workspaces.get(workspace_id)
    repository = MonitorRepository()
    now = datetime.now(UTC)
    with unit_of_work(context.session_factory, workspace_id=workspace_id) as session:
        schedule = repository.ensure_schedule(session, workspace_id, now)
        previous = repository.previous_findings(session, workspace_id)
        history = repository.recent_graylog_findings(session, workspace_id, now - timedelta(days=7))
    metrics, logs, errors, _notices = _observability(context, workspace_id)
    projects = _monitor_projects(
        schedule.sentry_projects or _sentry_project_names(context, workspace_id), errors
    )
    _remember_monitored(workspace_id, schedule.services, projects, schedule.sentry_project_cap)

    def analyze(group: list[Any], evidence_ids: set[UUID]) -> IncidentReport | None:
        return _monitor_analysis(context, workspace_id, group, evidence_ids)

    try:
        findings, grafana_error, graylog_error, sentry_error = gather(
            schedule,
            metrics=metrics,
            logs=logs,
            errors=errors,
            projects=projects,
            previous_rows=previous,
            now=now,
        )
        with unit_of_work(context.session_factory, workspace_id=workspace_id) as session:
            finding_ids = record_findings(session, repository, workspace_id, run_id, findings)
            summary = apply_incidents(
                session,
                repository,
                workspace_id=workspace_id,
                workspace_name=workspace.name,
                run_id=run_id,
                schedule=schedule,
                findings=findings,
                finding_ids=finding_ids,
                now=now,
                analyze=analyze,
                previous_rows=previous,
                history_rows=history,
            )
            repository.finish_run(
                session,
                workspace_id,
                run_id,
                status="done",
                summary=summary,
                grafana_error=grafana_error,
                graylog_error=graylog_error,
                sentry_error=sentry_error,
            )
    except Exception as exc:
        _fail_monitor_run(context, workspace_id, run_id, type(exc).__name__)


def _fail_monitor_run(
    context: AppContext, workspace_id: UUID, run_id: UUID, error_class: str
) -> None:
    from engineering_agent.persistence.repositories.monitoring import MonitorRepository

    repository = MonitorRepository()
    now = datetime.now(UTC)
    with unit_of_work(context.session_factory, workspace_id=workspace_id) as session:
        attempts = repository.attempts(session, workspace_id, run_id)
        retry = attempts < MAX_ATTEMPTS
        repository.finish_run(
            session,
            workspace_id,
            run_id,
            status="queued" if retry else "failed",
            summary=error_class,
            grafana_error=error_class,
            graylog_error="",
            sentry_error="",
            available_at=now + timedelta(seconds=30 * attempts) if retry else None,
        )


def _monitor_analysis(
    context: AppContext,
    workspace_id: UUID,
    findings: list[Any],
    evidence_ids: set[UUID],
) -> IncidentReport | None:
    try:
        model = assigned_model(context, workspace_id, Role.devops)
    except NotFound:
        return None
    lines = [f"{item.source} {item.service} {item.summary}" for item in findings]
    cited = ", ".join(str(item) for item in evidence_ids)
    result = build_llm(context, workspace_id, model).complete(
        model=model,
        messages=[
            Message(
                role="user",
                content=(
                    "Write an incident report from these monitoring findings. "
                    "Confirmed findings must cite only these evidence ids: "
                    f"{cited}. Do not invent metrics or log lines. "
                    "Put uncertain causes in hypotheses.\n" + "\n".join(lines)
                ),
            )
        ],
        tools=[],
        response_model=IncidentReport,
        timeout_s=120,
    )
    if not result.parsed:
        return None
    try:
        report = IncidentReport.model_validate(result.parsed)
        validate_incident_evidence(report, evidence_ids)
    except (PolicyError, ValueError):
        return None
    return report


def _monitor_projects(entries: list[str], errors: object) -> list[str]:
    """Expand platform:<name> entries with the platforms Sentry reports for allowlisted projects."""
    from engineering_agent.domain.monitoring import resolve_sentry_projects, wants_platforms

    platforms: dict[str, str] = {}
    lookup = getattr(errors, "project_platforms", None)
    if wants_platforms(entries) and callable(lookup):
        try:
            platforms = dict(lookup())
        except EngineeringAgentError as exc:
            import structlog

            structlog.get_logger(__name__).warning(
                "sentry_platforms_failed", error=type(exc).__name__
            )
    return resolve_sentry_projects(entries, platforms)


_MONITORED: dict[UUID, tuple[float, list[str]]] = {}
_MONITORED_TTL = 3600.0


def _remember_monitored(
    workspace_id: UUID, services: list[dict[str, object]], projects: list[str], cap: int
) -> list[str]:
    import time

    from engineering_agent.domain.monitoring import monitored_services

    names = monitored_services(services, projects[: max(1, cap)])
    _MONITORED[workspace_id] = (time.monotonic() + _MONITORED_TTL, names)
    return names


def monitored_service_names(context: AppContext, workspace_id: UUID) -> list[str]:
    """Services the next run checks. Resolving platform entries asks Sentry, so it is cached."""
    import time

    from engineering_agent.persistence.repositories.monitoring import MonitorRepository

    cached = _MONITORED.get(workspace_id)
    if cached is not None and cached[0] > time.monotonic():
        return list(cached[1])
    with unit_of_work(context.session_factory, workspace_id=workspace_id) as session:
        schedule = MonitorRepository().ensure_schedule(session, workspace_id, datetime.now(UTC))
    entries = schedule.sentry_projects or _sentry_project_names(context, workspace_id)
    errors = None
    if schedule.sentry_enabled:
        try:
            _metrics, _logs, errors, _notices = _observability(context, workspace_id)
        except EngineeringAgentError:
            errors = None
    projects = _monitor_projects(entries, errors)
    return _remember_monitored(
        workspace_id, schedule.services, projects, schedule.sentry_project_cap
    )


def _sentry_project_names(context: AppContext, workspace_id: UUID) -> list[str]:
    with unit_of_work(context.session_factory, workspace_id=workspace_id) as session:
        raw = session.execute(
            text(
                """
                SELECT settings FROM integrations
                WHERE workspace_id = :workspace_id AND kind = 'sentry' AND status = 'active'
                """
            ),
            {"workspace_id": workspace_id},
        ).scalar_one_or_none()
    return [str(item) for item in _string_list(_settings(raw).get("projects"))]


def manual_monitor(context: AppContext, workspace_id: UUID) -> dict[str, object]:
    from engineering_agent.application.monitoring import MonitorService

    service = MonitorService(
        context.session_factory,
        lambda: context.workspaces.get(workspace_id),
        lambda wid, rid: execute_monitor_run(context, wid, rid),
    )
    return service.run()


def _start_monitor(context: AppContext) -> Any:
    import threading
    import time

    import structlog

    from engineering_agent.application.monitoring import MonitorService

    log = structlog.get_logger(__name__)

    def loop() -> None:
        while True:
            try:
                monitor_tick(context)
                while monitor_once(context):
                    pass
            except Exception as exc:
                log.warning("monitor_cycle_failed", error=type(exc).__name__)
            time.sleep(60)

    def active() -> WorkspaceView:
        return _active_workspace(context)

    def monitored(workspace_id: UUID) -> list[str]:
        try:
            return monitored_service_names(context, workspace_id)
        except Exception as exc:
            log.warning("monitored_services_failed", error=type(exc).__name__)
            return []

    def warm() -> None:
        try:
            monitored(active().id)
        except Exception as exc:
            log.warning("monitored_services_failed", error=type(exc).__name__)

    threading.Thread(target=warm, name="monitor-warm", daemon=True).start()
    threading.Thread(target=loop, name="monitor", daemon=True).start()

    return MonitorService(
        context.session_factory,
        active,
        lambda workspace_id, run_id: execute_monitor_run(context, workspace_id, run_id),
        monitored,
    )


def _active_workspace(context: AppContext) -> WorkspaceView:
    raw = read_active_workspace(context.settings.paths.active_workspace_file)
    if raw is None:
        raise NotFound("no active workspace")
    return context.workspaces.require_active(UUID(raw))


def _start_incident_actions(context: AppContext) -> IncidentWorkbench:
    """The incident page's Hand off, Investigate and Resolve buttons."""
    workbench = IncidentWorkbench(
        context.session_factory,
        lambda: _active_workspace(context),
        tracker=lambda workspace_id: _jira_client(context, workspace_id),
        repository=lambda workspace_id, service: _service_repository(
            context, workspace_id, service
        ),
        open_conversation=lambda workspace, tools, prompt, rounds, writable, final: (
            _incident_conversation(context, workspace, tools, prompt, rounds, writable, final)
        ),
        repo_tools=lambda path, writable: repo_tools(path, writable=writable),
        work_root=lambda workspace_id: context.settings.paths.worktree_root(str(workspace_id))
        / "incidents",
        commands=command_runner(),
    )
    workbench.recover()
    return workbench


def _incident_conversation(
    context: AppContext,
    workspace: WorkspaceView,
    extra: Sequence[Tool],
    prompt: str,
    rounds: int,
    writable: bool,
    final: str,
) -> ChatSession:
    """The engineer's model with read-only monitoring tools plus the checkout's tools."""
    model = assigned_model(context, workspace.id, Role.engineer)
    monitoring, _notices = _tools_for(context, workspace, Role.devops, {})
    tools = [tool for tool in monitoring if tool.permission == Permission.read] + list(extra)
    return ChatSession(
        llm=build_llm(context, workspace.id, model),
        model=model,
        tools=tools,
        system_prompt=prompt,
        workspace=WorkspaceContext(
            workspace_id=workspace.id,
            data_dir=str(context.settings.paths.workspace_dir(str(workspace.id))),
            binding={},
        ),
        role_ceiling=Permission.write if writable else Permission.read,
        workspace_ceiling=workspace.permission_ceiling,
        # Only edits inside the throwaway clone are approved; the operator asked for them.
        approver=lambda name, _arguments: writable and name == REPO_EDIT,
        final_instruction=final,
        rounds=rounds,
    )


def _service_repository(
    context: AppContext, workspace_id: UUID, service: str
) -> RepoTarget | None:
    """The allowlisted repository of a monitored service, reached over SSH when configured."""
    if not service:
        return None
    with unit_of_work(context.session_factory, workspace_id=workspace_id) as session:
        rows = (
            session.execute(
                text(
                    """
                    SELECT allowances.external_id, allowances.clone_url,
                           integrations.base_url, integrations.settings
                    FROM repository_allowances AS allowances
                    JOIN integrations ON integrations.id = allowances.integration_id
                    WHERE allowances.workspace_id = :workspace_id AND allowances.enabled
                      AND integrations.status = 'active'
                      AND integrations.kind IN ('gitlab', 'github')
                    """
                ),
                {"workspace_id": workspace_id},
            )
            .mappings()
            .all()
        )
        schedule = MonitorRepository().ensure_schedule(session, workspace_id, datetime.now(UTC))
    override = ""
    for entry in schedule.services:
        if isinstance(entry, dict) and str(entry.get("name") or "") == service:
            override = str(entry.get("repository") or "")
    by_path = {str(row["external_id"]): row for row in rows}
    path = pick_repository(service, sorted(by_path), override)
    if path is None:
        return None
    row = by_path[path]
    base_url = str(row["base_url"]).rstrip("/")
    ssh_base = str(_settings(row["settings"]).get("ssh_base") or "").rstrip("/")
    clone_url = (
        f"{ssh_base}/{path}.git" if ssh_base else str(row["clone_url"] or f"{base_url}/{path}.git")
    )
    return RepoTarget(path=path, clone_url=clone_url, web_url=f"{base_url}/{path}")


def build_chat(
    context: AppContext,
    workspace: WorkspaceView,
    role: Role,
    approver: Callable[[str, dict[str, object]], bool],
    *,
    defer_writes: bool = False,
    system_prompt: str | None = None,
    final_instruction: str | None = None,
    omit_tools: tuple[str, ...] = (),
) -> tuple[ChatSession, list[str]]:
    model = assigned_model(context, workspace.id, role)
    profile = PROFILES[role]
    tools, notices = _tools_for(context, workspace, role, {})
    if omit_tools:
        blocked = set(omit_tools)
        tools = [tool for tool in tools if tool.name not in blocked]
    session = ChatSession(
        llm=build_llm(context, workspace.id, model),
        model=model,
        tools=tools,
        system_prompt=system_prompt or chat_prompt(profile.system_prompt),
        workspace=WorkspaceContext(
            workspace_id=workspace.id,
            data_dir=str(context.settings.paths.workspace_dir(str(workspace.id))),
            binding={},
        ),
        role_ceiling=profile.permission_ceiling,
        workspace_ceiling=workspace.permission_ceiling,
        approver=approver,
        defer_writes=defer_writes,
        final_instruction=final_instruction,
    )
    return session, notices


def _browser_chat(context: AppContext) -> BrowserChat:
    def open_session(role_name: str) -> tuple[ChatSession, list[str]]:
        try:
            role = Role(role_name)
        except ValueError as exc:
            raise InvalidRequest("unknown role") from exc
        raw = read_active_workspace(context.settings.paths.active_workspace_file)
        if raw is None:
            raise NotFound("no active workspace")
        workspace = context.workspaces.require_active(UUID(raw))
        return build_chat(
            context,
            workspace,
            role,
            lambda _name, _arguments: False,
            defer_writes=True,
        )

    return BrowserChat(open_session)


def _runner(context: AppContext, workspace: WorkspaceView, task: TaskRecord) -> Runner:
    tools, _notices = _tools_for(context, workspace, task.role, task.binding)
    return Runner(
        store=context.tasks,
        llm=build_llm(context, workspace.id, task.model_snapshot),
        tools=tools,
        retriever=context.knowledge,
    )


def _tools_for(
    context: AppContext,
    workspace: WorkspaceView,
    role: Role,
    binding: dict[str, str],
) -> tuple[list[Tool], list[str]]:
    notices: list[str] = []
    writes = permission_allows(workspace.permission_ceiling, Permission.write)
    available = fixture_tools()
    hosting = _git_host(context, workspace.id, binding)
    if hosting is None and _gitlab_waiting(context, workspace.id):
        notices.append("GitLab is waiting for the code from your phone.")
    if hosting is not None:
        available.extend(git_tools(hosting))
        available.extend(
            worktree_tools(
                commands=command_runner(),
                hosting=hosting,
                worktree_root_for=lambda workspace_id: context.settings.paths.worktree_root(
                    str(workspace_id)
                ),
            )
        )
    metrics, logs, errors, service_notices = _observability(context, workspace.id)
    notices.extend(service_notices)
    if metrics is not None or logs is not None or errors is not None:
        available.extend(observability_tools(metrics, logs, errors))
    brain, notice = optional_integration(
        "Sheypoor Brain", lambda: _brain_tools(context, workspace.id)
    )
    if notice:
        notices.append(notice)
    if brain:
        available.extend(brain)
    tracker, notice = optional_integration("Jira", lambda: _jira_client(context, workspace.id))
    if notice:
        notices.append(notice)
    if tracker is not None:
        available.extend(jira_tools(tracker))
    mailbox, notice = _teams_mailbox(context, workspace.id)
    if notice:
        notices.append(notice)
    if mailbox is not None:
        available.extend(teams_tools(mailbox))
    return select_tools(role, available, writes_enabled=writes), notices


def connect_graylog(
    context: AppContext,
    workspace_id: UUID,
    *,
    base_url: str,
    username: str,
    password: str,
) -> str:
    root = base_url.rstrip("/")
    client = GraylogClient(username=username, password=password, base_url=root)
    version = client.version()
    context.secrets.set_secret(workspace_id, SecretPurpose.graylog.value, password)
    settings = json.dumps({"username": username, "auth": "basic"})
    with unit_of_work(context.session_factory, workspace_id=workspace_id) as session:
        session.execute(
            text(
                """
                INSERT INTO integrations (id, workspace_id, kind, name, base_url, status, settings)
                VALUES (:id, :workspace_id, 'graylog', 'graylog', :base_url, 'active', CAST(:settings AS jsonb))
                ON CONFLICT (workspace_id, kind, name)
                DO UPDATE SET base_url = EXCLUDED.base_url, status = 'active', settings = EXCLUDED.settings
                """
            ),
            {"id": uuid4(), "workspace_id": workspace_id, "base_url": root, "settings": settings},
        )
    return version


def connect_sentry(
    context: AppContext,
    workspace_id: UUID,
    *,
    base_url: str,
    username: str,
    password: str,
) -> tuple[str, list[str]]:
    root = base_url.rstrip("/")
    client = SentryClient(
        username=username,
        password=password,
        organization="sentry",
        project_allowlist=frozenset(),
        base_url=root,
    )
    organizations = client.organizations()
    if not organizations:
        raise IntegrationError("Sentry did not return an organization")
    organization = organizations[0]
    client._org = organization
    projects = client.project_slugs()
    context.secrets.set_secret(workspace_id, SecretPurpose.sentry.value, password)
    settings = json.dumps(
        {
            "username": username,
            "auth": "session",
            "organization": organization,
            "projects": projects,
        }
    )
    with unit_of_work(context.session_factory, workspace_id=workspace_id) as session:
        session.execute(
            text(
                """
                INSERT INTO integrations (id, workspace_id, kind, name, base_url, status, settings)
                VALUES (:id, :workspace_id, 'sentry', 'sentry', :base_url, 'active', CAST(:settings AS jsonb))
                ON CONFLICT (workspace_id, kind, name)
                DO UPDATE SET base_url = EXCLUDED.base_url, status = 'active', settings = EXCLUDED.settings
                """
            ),
            {"id": uuid4(), "workspace_id": workspace_id, "base_url": root, "settings": settings},
        )
    return organization, projects


def connect_grafana(
    context: AppContext,
    workspace_id: UUID,
    *,
    base_url: str,
    username: str,
    password: str,
) -> list[str]:
    root = base_url.rstrip("/")
    if root.endswith("/login"):
        root = root[: -len("/login")]
    client = GrafanaClient(
        username=username,
        password=password,
        base_url=root,
        datasource_allowlist=frozenset(),
    )
    datasources = client.list_datasources()
    context.secrets.set_secret(workspace_id, SecretPurpose.grafana.value, password)
    settings = json.dumps({"username": username, "auth": "session", "datasources": datasources})
    with unit_of_work(context.session_factory, workspace_id=workspace_id) as session:
        session.execute(
            text(
                """
                INSERT INTO integrations (id, workspace_id, kind, name, base_url, status, settings)
                VALUES (:id, :workspace_id, 'grafana', 'grafana', :base_url, 'active', CAST(:settings AS jsonb))
                ON CONFLICT (workspace_id, kind, name)
                DO UPDATE SET base_url = EXCLUDED.base_url, status = 'active', settings = EXCLUDED.settings
                """
            ),
            {"id": uuid4(), "workspace_id": workspace_id, "base_url": root, "settings": settings},
        )
    return datasources


def connect_jira(
    context: AppContext,
    workspace_id: UUID,
    *,
    base_url: str,
    username: str,
    password: str,
    board_id: int,
    project_key: str,
) -> None:
    root = base_url.rstrip("/")
    marker = "/secure/"
    if marker in root:
        root = root.split(marker, 1)[0]
    JiraClient(
        username=username,
        password=password,
        base_url=root,
        project_key=project_key,
        board_id=board_id,
    )
    context.secrets.set_secret(workspace_id, SecretPurpose.jira.value, password)
    settings = json.dumps(
        {"username": username, "board_id": board_id, "project_key": project_key.upper()}
    )
    with unit_of_work(context.session_factory, workspace_id=workspace_id) as session:
        session.execute(
            text(
                """
                INSERT INTO integrations (id, workspace_id, kind, name, base_url, status, settings)
                VALUES (:id, :workspace_id, 'jira', 'jira', :base_url, 'active', CAST(:settings AS jsonb))
                ON CONFLICT (workspace_id, kind, name)
                DO UPDATE SET base_url = EXCLUDED.base_url, status = 'active', settings = EXCLUDED.settings
                """
            ),
            {
                "id": uuid4(),
                "workspace_id": workspace_id,
                "base_url": root,
                "settings": settings,
            },
        )


def _jira_client(context: AppContext, workspace_id: UUID) -> JiraClient | None:
    with unit_of_work(context.session_factory, workspace_id=workspace_id) as session:
        row = (
            session.execute(
                text(
                    """
                    SELECT base_url, settings FROM integrations
                    WHERE workspace_id = :workspace_id AND kind = 'jira' AND status = 'active'
                    """
                ),
                {"workspace_id": workspace_id},
            )
            .mappings()
            .first()
        )
    if row is None:
        return None
    settings = _settings(row["settings"])
    password = _optional_secret(context, workspace_id, SecretPurpose.jira.value)
    username = str(settings.get("username") or "")
    project_key = str(settings.get("project_key") or "")
    try:
        board_id = int(str(settings.get("board_id")))
    except (TypeError, ValueError):
        return None
    if password is None or not username or not project_key:
        return None
    return JiraClient(
        username=username,
        password=password,
        base_url=str(row["base_url"]),
        project_key=project_key,
        board_id=board_id,
    )


def _optional_secret(context: AppContext, workspace_id: UUID, purpose: str) -> str | None:
    try:
        return context.secrets.reveal(workspace_id, purpose)
    except SecretNotFound:
        return None


def connect_brain(
    context: AppContext,
    workspace_id: UUID,
    *,
    base_url: str,
    name: str,
    token: str,
) -> int:
    tools = McpClient(base_url=base_url, token=token).list_tools()
    context.secrets.set_secret(workspace_id, SecretPurpose.brain.value, token)
    with unit_of_work(context.session_factory, workspace_id=workspace_id) as session:
        session.execute(
            text(
                """
                INSERT INTO integrations (id, workspace_id, kind, name, base_url, status, settings)
                VALUES (:id, :workspace_id, 'mcp', :name, :base_url, 'active', CAST(:settings AS jsonb))
                ON CONFLICT (workspace_id, kind, name)
                DO UPDATE SET base_url = EXCLUDED.base_url, status = 'active', settings = EXCLUDED.settings
                """
            ),
            {
                "id": uuid4(),
                "workspace_id": workspace_id,
                "name": name,
                "base_url": base_url.rstrip("/"),
                "settings": json.dumps({"auth": "bearer"}),
            },
        )
    return len(tools)


def _brain_tools(context: AppContext, workspace_id: UUID) -> list[Tool]:
    with unit_of_work(context.session_factory, workspace_id=workspace_id) as session:
        row = (
            session.execute(
                text(
                    """
                    SELECT base_url FROM integrations
                    WHERE workspace_id = :workspace_id AND kind = 'mcp' AND status = 'active'
                    ORDER BY name
                    LIMIT 1
                    """
                ),
                {"workspace_id": workspace_id},
            )
            .mappings()
            .first()
        )
    if row is None:
        return []
    token = _optional_secret(context, workspace_id, SecretPurpose.brain.value)
    if token is None:
        return []
    return brain_tools(McpClient(base_url=str(row["base_url"]), token=token))


def stage_gitlab(
    context: AppContext,
    workspace_id: UUID,
    *,
    base_url: str,
    username: str,
    password: str,
) -> None:
    context.secrets.set_secret(workspace_id, SecretPurpose.gitlab.value, password)
    _save_gitlab_row(
        context,
        workspace_id,
        base_url=base_url,
        settings={"username": username, "auth": "password"},
    )


def finish_gitlab(context: AppContext, workspace_id: UUID, otp: str) -> int:
    code = otp.strip()
    if not code:
        raise InvalidRequest("the phone code is empty")
    row = _gitlab_row(context, workspace_id)
    if row is None:
        raise NotFound("GitLab is not waiting for a code")
    settings = _settings(row["settings"])
    if settings.get("auth") != "password":
        raise InvalidRequest("GitLab is already connected")
    password = _optional_secret(context, workspace_id, SecretPurpose.gitlab.value)
    username = str(settings.get("username") or "")
    if password is None or not username:
        raise NotFound("GitLab password is not stored")
    signed_in = gitlab_sign_in(
        base_url=str(row["base_url"]),
        username=username,
        password=password,
        otp=code,
    )
    context.secrets.set_secret(workspace_id, SecretPurpose.gitlab.value, signed_in.credential)
    _save_gitlab_row(
        context,
        workspace_id,
        base_url=str(row["base_url"]),
        settings={"username": username, "auth": signed_in.scheme},
    )
    for path, clone_url in signed_in.projects:
        allow_repository(
            context,
            workspace_id,
            kind=IntegrationKind.gitlab.value,
            name="gitlab",
            base_url=str(row["base_url"]),
            external_id=path,
            clone_url=clone_url or None,
        )
    return len(signed_in.projects)


def _finish_git(context: AppContext, otp: str) -> dict[str, object]:
    raw = read_active_workspace(context.settings.paths.active_workspace_file)
    if raw is None:
        raise NotFound("no active workspace")
    count = finish_gitlab(context, UUID(raw), otp)
    return {"repos": count}


def _save_gitlab_row(
    context: AppContext,
    workspace_id: UUID,
    *,
    base_url: str,
    settings: dict[str, object],
) -> None:
    with unit_of_work(context.session_factory, workspace_id=workspace_id) as session:
        session.execute(
            text(
                """
                INSERT INTO integrations (id, workspace_id, kind, name, base_url, status, settings)
                VALUES (:id, :workspace_id, 'gitlab', 'gitlab', :base_url, 'active', CAST(:settings AS jsonb))
                ON CONFLICT (workspace_id, kind, name)
                DO UPDATE SET base_url = EXCLUDED.base_url, status = 'active', settings = EXCLUDED.settings
                """
            ),
            {
                "id": uuid4(),
                "workspace_id": workspace_id,
                "base_url": base_url.rstrip("/"),
                "settings": json.dumps(settings),
            },
        )


def _gitlab_row(context: AppContext, workspace_id: UUID) -> dict[str, object] | None:
    with unit_of_work(context.session_factory, workspace_id=workspace_id) as session:
        row = (
            session.execute(
                text(
                    """
                    SELECT base_url, settings FROM integrations
                    WHERE workspace_id = :workspace_id AND kind = 'gitlab' AND name = 'gitlab'
                      AND status = 'active'
                    """
                ),
                {"workspace_id": workspace_id},
            )
            .mappings()
            .first()
        )
    if row is None:
        return None
    return {"base_url": row["base_url"], "settings": row["settings"]}


def _gitlab_waiting(context: AppContext, workspace_id: UUID) -> bool:
    row = _gitlab_row(context, workspace_id)
    if row is None:
        return False
    return _settings(row["settings"]).get("auth") == "password"


def _git_host(
    context: AppContext, workspace_id: UUID, binding: dict[str, str]
) -> GitHosting | None:
    name = binding.get("git_integration")
    with unit_of_work(context.session_factory, workspace_id=workspace_id) as session:
        if name:
            statement = text(
                """
                SELECT id, kind, name, base_url, settings FROM integrations
                WHERE workspace_id = :workspace_id AND name = :name AND status = 'active'
                """
            )
            parameters: dict[str, object] = {"workspace_id": workspace_id, "name": name}
        else:
            statement = text(
                """
                SELECT id, kind, name, base_url, settings FROM integrations
                WHERE workspace_id = :workspace_id AND status = 'active'
                  AND kind IN ('github', 'gitlab')
                ORDER BY CASE kind WHEN 'gitlab' THEN 0 ELSE 1 END
                LIMIT 1
                """
            )
            parameters = {"workspace_id": workspace_id}
        row = session.execute(statement, parameters).mappings().first()
        if row is None:
            if name:
                raise NotFound(f"integration {name} is not configured")
            return None
        allowed = session.execute(
            text(
                """
                SELECT external_id FROM repository_allowances
                WHERE workspace_id = :workspace_id AND integration_id = :integration_id AND enabled
                """
            ),
            {"workspace_id": workspace_id, "integration_id": row["id"]},
        ).scalars()
        allowlist = frozenset(str(item) for item in allowed)
    settings = _settings(row["settings"])
    if settings.get("auth") == "password":
        return None
    token = _optional_secret(context, workspace_id, str(row["kind"]))
    if token is None:
        if name:
            raise NotFound(f"no {row['kind']} secret in this workspace")
        return None
    if row["kind"] == IntegrationKind.github.value:
        return GitHubClient(token=token, allowlist=allowlist, base_url=str(row["base_url"]))
    if row["kind"] == IntegrationKind.gitlab.value:
        return GitLabClient(
            token=token,
            allowlist=allowlist,
            base_url=str(row["base_url"]),
            auth=str(settings.get("auth") or "private-token"),
        )
    if name:
        raise InvalidRequest(f"{name} is not a git integration")
    return None


def _observability(
    context: AppContext, workspace_id: UUID
) -> tuple[GrafanaClient | None, GraylogClient | None, SentryClient | None, list[str]]:
    metrics: GrafanaClient | None = None
    logs: GraylogClient | None = None
    errors: SentryClient | None = None
    notices: list[str] = []
    with unit_of_work(context.session_factory, workspace_id=workspace_id) as session:
        rows = (
            session.execute(
                text(
                    """
                    SELECT kind, base_url, settings FROM integrations
                    WHERE workspace_id = :workspace_id AND status = 'active'
                    """
                ),
                {"workspace_id": workspace_id},
            )
            .mappings()
            .all()
        )
    for row in rows:
        settings = _settings(row["settings"])
        kind = str(row["kind"])
        token = _optional_secret(context, workspace_id, kind)
        if token is None:
            continue
        base_url = str(row["base_url"])
        username = str(settings.get("username") or "")
        auth = settings.get("auth")
        if kind == IntegrationKind.grafana.value:
            datasources = frozenset(str(item) for item in _string_list(settings.get("datasources")))

            def open_grafana(
                base_url: str = base_url,
                username: str = username,
                password: str = token,
                datasources: frozenset[str] = datasources,
                session_auth: bool = auth == "session",
            ) -> GrafanaClient:
                if session_auth:
                    return GrafanaClient(
                        username=username,
                        password=password,
                        base_url=base_url,
                        datasource_allowlist=datasources,
                    )
                return GrafanaClient(
                    token=password, base_url=base_url, datasource_allowlist=datasources
                )

            metrics, notice = optional_integration("Grafana", open_grafana)
            if notice:
                notices.append(notice)
        elif kind == IntegrationKind.graylog.value:

            def open_graylog(
                base_url: str = base_url,
                username: str = username,
                password: str = token,
                basic_auth: bool = auth == "basic",
            ) -> GraylogClient:
                if basic_auth:
                    return GraylogClient(username=username, password=password, base_url=base_url)
                return GraylogClient(token=password, base_url=base_url)

            logs, notice = optional_integration("Graylog", open_graylog)
            if notice:
                notices.append(notice)
        elif kind == IntegrationKind.sentry.value:
            projects = frozenset(str(item) for item in _string_list(settings.get("projects")))
            organization = str(settings.get("organization") or "")
            if organization:

                def open_sentry(
                    base_url: str = base_url,
                    username: str = username,
                    password: str = token,
                    organization: str = organization,
                    projects: frozenset[str] = projects,
                    session_auth: bool = auth == "session",
                ) -> SentryClient:
                    if session_auth:
                        return SentryClient(
                            username=username,
                            password=password,
                            organization=organization,
                            project_allowlist=projects,
                            base_url=base_url,
                        )
                    return SentryClient(
                        token=password,
                        organization=organization,
                        project_allowlist=projects,
                        base_url=base_url,
                    )

                errors, notice = optional_integration("Sentry", open_sentry)
                if notice:
                    notices.append(notice)
    return metrics, logs, errors, notices


def _settings(value: object) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value:
        loaded = json.loads(value)
        if isinstance(loaded, dict):
            return loaded
    return {}


def _string_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value]
