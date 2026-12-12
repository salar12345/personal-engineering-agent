"""Command line. Tokens are read from stdin, never from argv."""

from __future__ import annotations

import sys
from uuid import UUID

import typer

from engineering_agent.composition import (
    AppContext,
    allow_repository,
    assign_model,
    build_chat,
    build_context,
    connect_brain,
    connect_grafana,
    connect_graylog,
    connect_jira,
    connect_sentry,
    decide_task,
    finish_gitlab,
    list_repositories,
    manual_monitor,
    ping_model,
    resume_task,
    stage_gitlab,
    start_review,
    start_task,
    worker_once,
)
from engineering_agent.core.errors import IntegrationAuthError, OtpRequired
from engineering_agent.core.files import read_active_workspace, write_active_workspace
from engineering_agent.domain.enums import (
    Permission,
    Role,
    TaskStatus,
    WorkspaceKind,
    WorkspaceStatus,
)
from engineering_agent.domain.records import TaskRecord
from engineering_agent.llm.catalog import model_by_key

app = typer.Typer(no_args_is_help=True, add_completion=False)
workspace_app = typer.Typer(no_args_is_help=True, add_completion=False)
secret_app = typer.Typer(no_args_is_help=True, add_completion=False)
model_app = typer.Typer(no_args_is_help=True, add_completion=False)
task_app = typer.Typer(no_args_is_help=True, add_completion=False)
approval_app = typer.Typer(no_args_is_help=True, add_completion=False)
knowledge_app = typer.Typer(no_args_is_help=True, add_completion=False)
git_app = typer.Typer(no_args_is_help=True, add_completion=False)
jira_app = typer.Typer(no_args_is_help=True, add_completion=False)
grafana_app = typer.Typer(no_args_is_help=True, add_completion=False)
graylog_app = typer.Typer(no_args_is_help=True, add_completion=False)
sentry_app = typer.Typer(no_args_is_help=True, add_completion=False)
monitor_app = typer.Typer(no_args_is_help=True, add_completion=False)
app.add_typer(workspace_app, name="workspace")
app.add_typer(secret_app, name="secret")
app.add_typer(model_app, name="models")
app.add_typer(task_app, name="task")
app.add_typer(approval_app, name="approval")
app.add_typer(knowledge_app, name="knowledge")
app.add_typer(git_app, name="git")
app.add_typer(jira_app, name="jira")
app.add_typer(grafana_app, name="grafana")
app.add_typer(graylog_app, name="graylog")
app.add_typer(sentry_app, name="sentry")
app.add_typer(monitor_app, name="monitor")


def _context() -> AppContext:
    return build_context()


def _echo_task(context: AppContext, task: TaskRecord) -> None:
    typer.echo(f"{task.id} {task.status.value}")
    if task.status != TaskStatus.awaiting_approval or task.plan is None:
        return
    approval = context.tasks.latest_approval(
        task.workspace_id, task.id, task.checkpoint.next_step_index
    )
    if approval is not None:
        typer.echo(f"approval {approval.id} {approval.tool_name} {approval.summary}")


def _active(context: AppContext) -> UUID:
    raw = read_active_workspace(context.settings.paths.active_workspace_file)
    if raw is None:
        raise typer.BadParameter("no active workspace; run workspace use")
    return UUID(raw)


@workspace_app.command("create")
def workspace_create(name: str, kind: WorkspaceKind = WorkspaceKind.company) -> None:
    context = _context()
    view = context.workspaces.create(name, kind)
    write_active_workspace(context.settings.paths.active_workspace_file, str(view.id))
    typer.echo(f"{view.id} {view.slug}")


@workspace_app.command("list")
def workspace_list() -> None:
    context = _context()
    for view in context.workspaces.list_workspaces():
        typer.echo(f"{view.id} {view.slug} {view.kind.value} {view.status.value}")


@workspace_app.command("use")
def workspace_use(workspace_id: UUID) -> None:
    context = _context()
    view = context.workspaces.get(workspace_id)
    write_active_workspace(context.settings.paths.active_workspace_file, str(view.id))
    typer.echo(view.slug)


@workspace_app.command("deactivate")
def workspace_deactivate(workspace_id: UUID) -> None:
    context = _context()
    view = context.workspaces.set_status(workspace_id, WorkspaceStatus.inactive)
    typer.echo(view.status.value)


@workspace_app.command("delete")
def workspace_delete(workspace_id: UUID) -> None:
    context = _context()
    context.workspaces.delete(workspace_id)
    typer.echo("deleted")


@workspace_app.command("ceiling")
def workspace_ceiling(level: Permission) -> None:
    context = _context()
    view = context.workspaces.set_ceiling(_active(context), level)
    typer.echo(view.permission_ceiling.value)


@secret_app.command("set")
def secret_set(purpose: str) -> None:
    """Read the secret from stdin so it is not stored in shell history."""
    plaintext = sys.stdin.read().strip()
    if not plaintext:
        raise typer.BadParameter("secret stdin is empty")
    context = _context()
    context.secrets.set_secret(_active(context), purpose, plaintext)
    typer.echo("stored")


@secret_app.command("rotate")
def secret_rotate(purpose: str) -> None:
    plaintext = sys.stdin.read().strip()
    if not plaintext:
        raise typer.BadParameter("secret stdin is empty")
    context = _context()
    context.secrets.set_secret(_active(context), purpose, plaintext)
    typer.echo("rotated")


@model_app.command("assign")
def models_assign(role: Role, provider: str, model_key: str) -> None:
    model = model_by_key(provider, model_key)
    if model is None:
        raise typer.BadParameter("unknown model")
    context = _context()
    assign_model(context, _active(context), role, model)
    typer.echo(f"{role.value} {provider}/{model_key}")


def _approve_chat(tool_name: str, arguments: dict[str, object]) -> bool:
    typer.echo(f"\napprove {tool_name}?")
    typer.echo(str(arguments))
    answer = input("approve? [y/N] ").strip().lower()
    return answer in {"y", "yes"}


@app.command("chat")
def chat(role: Role = Role.engineer) -> None:
    """Talk with the model assigned to this workspace role. Type exit to stop."""
    context = _context()
    workspace = context.workspaces.require_active(_active(context))
    session, notices = build_chat(context, workspace, role, _approve_chat)
    for notice in notices:
        typer.echo(notice)
    typer.echo(f"chat with {role.value}. Type exit to stop.")
    while True:
        try:
            line = input("you> ").strip()
        except (EOFError, KeyboardInterrupt):
            typer.echo("")
            break
        if not line:
            continue
        if line.lower() in {"exit", "quit"}:
            break
        typer.echo("agent> " + session.say(line))


@app.command("ping")
def llm_ping(role: Role = Role.engineer) -> None:
    """Send a fixed prompt through the model assigned to this workspace role."""
    context = _context()
    result = ping_model(context, _active(context), role)
    usage = result.usage
    typer.echo(result.message.content)
    typer.echo(f"input_tokens={usage.input_tokens} output_tokens={usage.output_tokens}")


@task_app.command("run")
def task_run(request: str, role: Role = Role.engineer) -> None:
    context = _context()
    workspace = context.workspaces.require_active(_active(context))
    _echo_task(context, start_task(context, workspace, role, request))


@task_app.command("resume")
def task_resume(task_id: UUID) -> None:
    context = _context()
    workspace = context.workspaces.require_active(_active(context))
    _echo_task(context, resume_task(context, workspace, task_id))


@approval_app.command("decide")
def approval_decide(approval_id: UUID, decision: str) -> None:
    if decision not in {"approve", "reject"}:
        raise typer.BadParameter("decision must be approve or reject")
    context = _context()
    workspace = context.workspaces.require_active(_active(context))
    task = decide_task(context, workspace, approval_id, approved=decision == "approve")
    _echo_task(context, task)


@git_app.command("connect")
def git_connect(base_url: str, username: str) -> None:
    """Save a GitLab password, then ask for the code from your phone."""
    if sys.stdin.isatty():
        import getpass

        password = getpass.getpass("GitLab password: ")
    else:
        password = sys.stdin.read().strip()
    if not password:
        raise typer.BadParameter("gitlab password is empty")
    context = _context()
    workspace_id = _active(context)
    stage_gitlab(context, workspace_id, base_url=base_url, username=username, password=password)
    typer.echo("Password saved. Type the code from your phone.")
    with open("/dev/tty", encoding="utf-8") as tty:
        code = tty.readline().strip()
    try:
        count = finish_gitlab(context, workspace_id, code)
    except (IntegrationAuthError, OtpRequired):
        typer.echo("GitLab rejected that code. The password is still saved.")
        raise typer.Exit(code=1) from None
    typer.echo(f"gitlab {username} repos={count}")


@git_app.command("allow")
def git_allow(kind: str, name: str, base_url: str, external_id: str, clone_url: str = "") -> None:
    context = _context()
    allow_repository(
        context,
        _active(context),
        kind=kind,
        name=name,
        base_url=base_url,
        external_id=external_id,
        clone_url=clone_url or None,
    )
    typer.echo(external_id)


@graylog_app.command("connect")
def graylog_connect(base_url: str, username: str) -> None:
    """Read the Graylog password from stdin. It is stored only after login succeeds."""
    password = sys.stdin.read().strip()
    if not password:
        raise typer.BadParameter("graylog password stdin is empty")
    context = _context()
    try:
        version = connect_graylog(
            context,
            _active(context),
            base_url=base_url,
            username=username,
            password=password,
        )
    except IntegrationAuthError:
        typer.echo("Graylog rejected that username or password. Nothing was stored.")
        raise typer.Exit(code=1) from None
    typer.echo(f"graylog {username} version={version}")


@sentry_app.command("connect")
def sentry_connect(base_url: str, username: str) -> None:
    """Read the Sentry password from stdin. It is stored only after login succeeds."""
    password = sys.stdin.read().strip()
    if not password:
        raise typer.BadParameter("sentry password stdin is empty")
    context = _context()
    try:
        organization, projects = connect_sentry(
            context,
            _active(context),
            base_url=base_url,
            username=username,
            password=password,
        )
    except IntegrationAuthError:
        typer.echo("Sentry rejected that username or password. Nothing was stored.")
        raise typer.Exit(code=1) from None
    typer.echo(f"sentry {username} organization={organization} projects={len(projects)}")


@grafana_app.command("connect")
def grafana_connect(base_url: str, username: str) -> None:
    """Read the Grafana password from stdin. It is stored only after login succeeds."""
    password = sys.stdin.read().strip()
    if not password:
        raise typer.BadParameter("grafana password stdin is empty")
    context = _context()
    try:
        datasources = connect_grafana(
            context,
            _active(context),
            base_url=base_url,
            username=username,
            password=password,
        )
    except IntegrationAuthError:
        typer.echo("Grafana rejected that username or password. Nothing was stored.")
        raise typer.Exit(code=1) from None
    typer.echo(f"grafana {username} datasources={len(datasources)}")


@jira_app.command("connect")
def jira_connect(base_url: str, username: str, board_id: int, project_key: str) -> None:
    """Read the Jira password from stdin. It is stored encrypted for this workspace."""
    password = sys.stdin.read().strip()
    if not password:
        raise typer.BadParameter("jira password stdin is empty")
    context = _context()
    try:
        connect_jira(
            context,
            _active(context),
            base_url=base_url,
            username=username,
            password=password,
            board_id=board_id,
            project_key=project_key,
        )
    except IntegrationAuthError:
        typer.echo("Jira rejected that username or password. Nothing was stored.")
        raise typer.Exit(code=1) from None
    typer.echo(f"jira {project_key.upper()} board {board_id}")


@git_app.command("repos")
def git_repos() -> None:
    context = _context()
    for kind, name, external_id, enabled in list_repositories(context, _active(context)):
        state = "enabled" if enabled else "disabled"
        typer.echo(f"{kind} {name} {external_id} {state}")


@app.command("review")
def review(integration: str, repository: str, change_request: str) -> None:
    context = _context()
    workspace = context.workspaces.require_active(_active(context))
    task = start_review(
        context,
        workspace,
        integration=integration,
        repository=repository,
        change_request=change_request,
        request=f"Review {repository} change request {change_request}.",
    )
    _echo_task(context, task)


@monitor_app.command("run")
def monitor_run() -> None:
    """Run monitoring once for the active workspace."""
    context = _context()
    result = manual_monitor(context, _active(context))
    typer.echo(f"{result.get('status')} {result.get('run_id')}")


@app.command("worker")
def worker() -> None:
    """Claim queued jobs until the queue is empty."""
    context = _context()
    ran = 0
    while worker_once(context):
        ran += 1
    typer.echo(f"jobs={ran}")


@knowledge_app.command("connect")
def knowledge_connect(base_url: str, name: str = "sheypoor-brain") -> None:
    """Read an MCP bearer token from stdin and store it after the server lists its tools."""
    token = sys.stdin.read().strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if not token:
        raise typer.BadParameter("knowledge token stdin is empty")
    context = _context()
    try:
        count = connect_brain(
            context, _active(context), base_url=base_url, name=name, token=token
        )
    except IntegrationAuthError:
        typer.echo("The knowledge server rejected that token. Nothing was stored.")
        raise typer.Exit(code=1) from None
    typer.echo(f"{name} tools={count}")


@knowledge_app.command("ingest")
def knowledge_ingest(path: str, personal: bool = False) -> None:
    context = _context()
    from pathlib import Path

    workspace_id = None if personal else _active(context)
    document_id = context.knowledge.ingest_file(Path(path), workspace_id=workspace_id)
    typer.echo(str(document_id))


@app.command("retain")
def retain() -> None:
    context = _context()
    payloads = context.retention.expire_payloads()
    audit = context.retention.purge_audit()
    typer.echo(f"payloads={payloads} audit={audit}")


@app.command("serve")
def serve() -> None:
    import uvicorn

    from engineering_agent.composition import build_api

    context_settings = _context().settings
    host = context_settings.bind_host
    port = context_settings.bind_port
    typer.echo(f"chat at http://{host}:{port}/")
    typer.echo(f"teams at http://{host}:{port}/teams")
    typer.echo(f"monitor at http://{host}:{port}/monitor")
    uvicorn.run(build_api(context_settings), host=host, port=port)


def main() -> None:
    app()
