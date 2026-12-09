"""Composition root. This is the only module that chooses concrete adapters."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, TypeVar
from uuid import UUID, uuid4

from fastapi import FastAPI
from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from engineering_agent.api.app import Runtime, create_app
from engineering_agent.application.chat import ChatSession, chat_prompt
from engineering_agent.application.commands import CommandRunner
from engineering_agent.application.knowledge import HashEmbedder
from engineering_agent.application.services import (
    KnowledgeService,
    RetentionService,
    SecretService,
    WorkspaceService,
)
from engineering_agent.core.config import Settings, load_settings
from engineering_agent.core.errors import (
    IntegrationAuthError,
    InvalidRequest,
    NotFound,
    SecretNotFound,
)
from engineering_agent.core.files import load_or_create_api_token, load_or_create_master_key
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
from engineering_agent.domain.policy import ensure_model_storage_allowed, permission_allows
from engineering_agent.domain.profiles import PROFILES
from engineering_agent.domain.records import TaskRecord, WorkspaceView
from engineering_agent.integrations.git.github import GitHubClient
from engineering_agent.integrations.git.gitlab import GitLabClient
from engineering_agent.integrations.git.port import GitHosting
from engineering_agent.integrations.grafana.client import GrafanaClient
from engineering_agent.integrations.graylog.client import GraylogClient
from engineering_agent.integrations.jira.client import JiraClient
from engineering_agent.integrations.sentry.client import SentryClient
from engineering_agent.llm.catalog import CATALOG
from engineering_agent.llm.openai_chat import OpenAIChatAdapter
from engineering_agent.llm.port import LLMPort
from engineering_agent.llm.xai_responses import XAIResponsesAdapter
from engineering_agent.orchestration.runner import Runner
from engineering_agent.persistence.orm import ProviderRow, UserRow
from engineering_agent.persistence.repositories.tasks import SqlTaskStore
from engineering_agent.persistence.session import make_engine, make_session_factory, unit_of_work
from engineering_agent.secrets.cipher import Cipher
from engineering_agent.tools.fixtures import fixture_tools
from engineering_agent.tools.git_tools import git_tools
from engineering_agent.tools.jira_tools import jira_tools
from engineering_agent.tools.observability import observability_tools
from engineering_agent.tools.port import Tool, WorkspaceContext
from engineering_agent.tools.registry import select_tools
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
    except IntegrationAuthError:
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
        token = context.token
        resolved = context.settings
    except Exception:
        resolved = settings or load_settings()
        token = "missing"
        if resolved.paths.api_token.exists():
            token = resolved.paths.api_token.read_text(encoding="utf-8").strip() or token
    return create_app(Runtime(settings=resolved, token=token))


def command_runner() -> CommandRunner:
    return CommandRunner()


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


def build_chat(
    context: AppContext,
    workspace: WorkspaceView,
    role: Role,
    approver: Callable[[str, dict[str, object]], bool],
) -> tuple[ChatSession, list[str]]:
    model = assigned_model(context, workspace.id, role)
    profile = PROFILES[role]
    tools, notices = _tools_for(context, workspace, role, {})
    session = ChatSession(
        llm=build_llm(context, workspace.id, model),
        model=model,
        tools=tools,
        system_prompt=chat_prompt(profile.system_prompt),
        workspace=WorkspaceContext(
            workspace_id=workspace.id,
            data_dir=str(context.settings.paths.workspace_dir(str(workspace.id))),
            binding={},
        ),
        role_ceiling=profile.permission_ceiling,
        workspace_ceiling=workspace.permission_ceiling,
        approver=approver,
    )
    return session, notices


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
    tracker, notice = optional_integration("Jira", lambda: _jira_client(context, workspace.id))
    if notice:
        notices.append(notice)
    if tracker is not None:
        available.extend(jira_tools(tracker))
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
                "base_url": base_url.rstrip("/"),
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


def _git_host(
    context: AppContext, workspace_id: UUID, binding: dict[str, str]
) -> GitHosting | None:
    name = binding.get("git_integration")
    if not name:
        return None
    with unit_of_work(context.session_factory, workspace_id=workspace_id) as session:
        row = (
            session.execute(
                text(
                    """
                    SELECT id, kind, base_url FROM integrations
                    WHERE workspace_id = :workspace_id AND name = :name AND status = 'active'
                    """
                ),
                {"workspace_id": workspace_id, "name": name},
            )
            .mappings()
            .first()
        )
        if row is None:
            raise NotFound(f"integration {name} is not configured")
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
    token = _optional_secret(context, workspace_id, str(row["kind"]))
    if token is None:
        raise NotFound(f"no {row['kind']} secret in this workspace")
    if row["kind"] == IntegrationKind.github.value:
        return GitHubClient(token=token, allowlist=allowlist, base_url=str(row["base_url"]))
    if row["kind"] == IntegrationKind.gitlab.value:
        return GitLabClient(token=token, allowlist=allowlist, base_url=str(row["base_url"]))
    raise InvalidRequest(f"{name} is not a git integration")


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
                    password: str = token,
                    organization: str = organization,
                    projects: frozenset[str] = projects,
                ) -> SentryClient:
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
