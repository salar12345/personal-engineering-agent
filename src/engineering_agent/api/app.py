"""Local HTTP delivery. Business rules stay in services."""

from __future__ import annotations

import secrets
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from fastapi import Cookie, Depends, FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from engineering_agent.core.config import Settings
from engineering_agent.core.errors import (
    EngineeringAgentError,
    IntegrationAuthError,
    InvalidRequest,
    NotFound,
    PermissionDenied,
)

CHAT_PAGE = Path(__file__).with_name("chat.html").read_text(encoding="utf-8")
GIT_PAGE = Path(__file__).with_name("git.html").read_text(encoding="utf-8")
TEAMS_PAGE = Path(__file__).with_name("teams.html").read_text(encoding="utf-8")
MONITOR_PAGE = Path(__file__).with_name("monitor.html").read_text(encoding="utf-8")
COOKIE = "engineering_agent"


class MonitorPort(Protocol):
    def get_schedule(self) -> dict[str, object]: ...

    def put_schedule(self, payload: dict[str, object]) -> dict[str, object]: ...

    def run(self) -> dict[str, object]: ...

    def runs(self) -> list[dict[str, object]]: ...

    def incidents(self) -> list[dict[str, object]]: ...

    def reports(self, service: str | None = None) -> list[dict[str, object]]: ...

    def incident(self, incident_id: str) -> dict[str, object]: ...

    def set_status(self, incident_id: str, status: str) -> dict[str, object]: ...

    def set_task(self, incident_id: str, payload: dict[str, object]) -> dict[str, object]: ...


class IncidentActionsPort(Protocol):
    def actions(self, incident_id: str) -> list[dict[str, Any]]: ...

    def recent_actions(self) -> list[dict[str, Any]]: ...

    def developers(self, query: str = "") -> list[dict[str, str]]: ...

    def hand_off(self, incident_id: str, payload: dict[str, object]) -> dict[str, Any]: ...

    def investigate(self, incident_id: str) -> dict[str, Any]: ...

    def resolve(self, incident_id: str) -> dict[str, Any]: ...


class ChatPort(Protocol):
    def send(self, session_id: str | None, message: str, role: str) -> dict[str, object]: ...

    def decide(self, session_id: str, approved: bool) -> dict[str, object]: ...


@dataclass
class Runtime:
    settings: Settings
    token: str
    whoami: Callable[[], dict[str, object]] | None = None
    chat: ChatPort | None = None
    finish_git: Callable[[str], dict[str, object]] | None = None
    teams_status: Callable[[], dict[str, object]] | None = None
    teams_watching: Callable[[bool], dict[str, object]] | None = None
    monitor: MonitorPort | None = None
    incident_actions: IncidentActionsPort | None = None


class ChatIn(BaseModel):
    message: str
    session_id: str | None = None
    role: str = "engineer"


class DecisionIn(BaseModel):
    session_id: str
    approved: bool


class GitCodeIn(BaseModel):
    otp: str


class TeamsWatchIn(BaseModel):
    enabled: bool


class MonitorScheduleIn(BaseModel):
    enabled: bool | None = None
    interval_seconds: int | None = None
    timezone: str | None = None
    grafana_enabled: bool | None = None
    graylog_enabled: bool | None = None
    sentry_enabled: bool | None = None
    notify_summary: bool | None = None
    notify_min_severity: str | None = None
    services: list[dict[str, object]] | None = None
    sentry_projects: list[str] | None = None
    sentry_project_cap: int | None = None
    thresholds: dict[str, float] | None = None


class IncidentTaskIn(BaseModel):
    status: str
    assignee: str = ""
    ref: str = ""
    note: str = ""


class HandOffIn(BaseModel):
    developer: str
    display_name: str = ""
    note: str = ""


class IncidentStatusIn(BaseModel):
    status: str


def create_app(runtime: Runtime) -> FastAPI:
    app = FastAPI(title="Engineering Agent", docs_url="/docs", redoc_url=None)
    app.state.runtime = runtime

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    def presented_token(
        authorization: str | None = Header(default=None),
        engineering_agent: str | None = Cookie(default=None, alias=COOKIE),
    ) -> str:
        if authorization and authorization.startswith("Bearer "):
            return authorization.removeprefix("Bearer ").strip()
        return engineering_agent or ""

    def require_token(presented: str = Depends(presented_token)) -> None:
        if not presented or not secrets.compare_digest(presented, runtime.token):
            raise HTTPException(status_code=401, detail="missing token")

    def chat_error(exc: EngineeringAgentError) -> HTTPException:
        if isinstance(exc, InvalidRequest):
            return HTTPException(status_code=400, detail=str(exc))
        if isinstance(exc, NotFound):
            return HTTPException(status_code=404, detail=str(exc))
        if isinstance(exc, PermissionDenied):
            return HTTPException(status_code=403, detail=str(exc))
        if isinstance(exc, IntegrationAuthError):
            return HTTPException(status_code=401, detail="GitLab rejected that code.")
        return HTTPException(status_code=502, detail=str(exc))

    @app.get("/", response_class=HTMLResponse)
    def chat_page() -> HTMLResponse:
        response = HTMLResponse(CHAT_PAGE)
        response.set_cookie(COOKIE, runtime.token, httponly=True, samesite="strict", path="/")
        return response

    @app.get("/git", response_class=HTMLResponse)
    def git_page() -> HTMLResponse:
        response = HTMLResponse(GIT_PAGE)
        response.set_cookie(COOKIE, runtime.token, httponly=True, samesite="strict", path="/")
        return response

    @app.get("/teams", response_class=HTMLResponse)
    def teams_page() -> HTMLResponse:
        response = HTMLResponse(TEAMS_PAGE)
        response.set_cookie(COOKIE, runtime.token, httponly=True, samesite="strict", path="/")
        return response

    @app.get("/monitor", response_class=HTMLResponse)
    def monitor_page() -> HTMLResponse:
        response = HTMLResponse(MONITOR_PAGE)
        response.set_cookie(COOKIE, runtime.token, httponly=True, samesite="strict", path="/")
        return response

    def monitor_api() -> MonitorPort:
        if runtime.monitor is None:
            raise HTTPException(status_code=503, detail="monitoring is not ready")
        return runtime.monitor

    @app.get("/v1/monitoring")
    def monitoring_schedule(_: None = Depends(require_token)) -> dict[str, object]:
        try:
            return monitor_api().get_schedule()
        except EngineeringAgentError as exc:
            raise chat_error(exc) from exc

    @app.put("/v1/monitoring")
    def monitoring_update(
        body: MonitorScheduleIn, _: None = Depends(require_token)
    ) -> dict[str, object]:
        try:
            return monitor_api().put_schedule(body.model_dump(exclude_none=True))
        except EngineeringAgentError as exc:
            raise chat_error(exc) from exc

    @app.post("/v1/monitoring/run")
    def monitoring_run(_: None = Depends(require_token)) -> dict[str, object]:
        try:
            return monitor_api().run()
        except EngineeringAgentError as exc:
            raise chat_error(exc) from exc

    @app.get("/v1/monitoring/runs")
    def monitoring_runs(_: None = Depends(require_token)) -> list[dict[str, object]]:
        try:
            return monitor_api().runs()
        except EngineeringAgentError as exc:
            raise chat_error(exc) from exc

    @app.get("/v1/monitoring/incidents")
    def monitoring_incidents(_: None = Depends(require_token)) -> list[dict[str, object]]:
        try:
            return monitor_api().incidents()
        except EngineeringAgentError as exc:
            raise chat_error(exc) from exc

    @app.get("/v1/monitoring/reports")
    def monitoring_reports(
        service: str | None = None, _: None = Depends(require_token)
    ) -> list[dict[str, object]]:
        try:
            return monitor_api().reports(service)
        except EngineeringAgentError as exc:
            raise chat_error(exc) from exc

    @app.get("/v1/monitoring/incidents/{incident_id}")
    def monitoring_incident(
        incident_id: str, _: None = Depends(require_token)
    ) -> dict[str, object]:
        try:
            return monitor_api().incident(incident_id)
        except EngineeringAgentError as exc:
            raise chat_error(exc) from exc

    @app.post("/v1/monitoring/incidents/{incident_id}/task")
    def monitoring_task(
        incident_id: str, body: IncidentTaskIn, _: None = Depends(require_token)
    ) -> dict[str, object]:
        try:
            return monitor_api().set_task(incident_id, body.model_dump())
        except EngineeringAgentError as exc:
            raise chat_error(exc) from exc

    @app.post("/v1/monitoring/incidents/{incident_id}/status")
    def monitoring_status(
        incident_id: str, body: IncidentStatusIn, _: None = Depends(require_token)
    ) -> dict[str, object]:
        try:
            return monitor_api().set_status(incident_id, body.status)
        except EngineeringAgentError as exc:
            raise chat_error(exc) from exc

    def actions_api() -> IncidentActionsPort:
        if runtime.incident_actions is None:
            raise HTTPException(status_code=503, detail="incident actions are not ready")
        return runtime.incident_actions

    @app.get("/v1/monitoring/developers")
    def monitoring_developers(
        query: str = "", _: None = Depends(require_token)
    ) -> list[dict[str, str]]:
        try:
            return actions_api().developers(query)
        except EngineeringAgentError as exc:
            raise chat_error(exc) from exc

    @app.get("/v1/monitoring/actions")
    def recent_incident_actions(_: None = Depends(require_token)) -> list[dict[str, Any]]:
        try:
            return [_plain(row) for row in actions_api().recent_actions()]
        except EngineeringAgentError as exc:
            raise chat_error(exc) from exc

    @app.get("/v1/monitoring/incidents/{incident_id}/actions")
    def incident_actions(
        incident_id: str, _: None = Depends(require_token)
    ) -> list[dict[str, Any]]:
        try:
            return [_plain(row) for row in actions_api().actions(incident_id)]
        except EngineeringAgentError as exc:
            raise chat_error(exc) from exc

    @app.post("/v1/monitoring/incidents/{incident_id}/handoff")
    def incident_handoff(
        incident_id: str, body: HandOffIn, _: None = Depends(require_token)
    ) -> dict[str, Any]:
        try:
            return actions_api().hand_off(incident_id, body.model_dump())
        except EngineeringAgentError as exc:
            raise chat_error(exc) from exc

    @app.post("/v1/monitoring/incidents/{incident_id}/investigate")
    def incident_investigate(
        incident_id: str, _: None = Depends(require_token)
    ) -> dict[str, Any]:
        try:
            return _plain(actions_api().investigate(incident_id))
        except EngineeringAgentError as exc:
            raise chat_error(exc) from exc

    @app.post("/v1/monitoring/incidents/{incident_id}/resolve")
    def incident_resolve(incident_id: str, _: None = Depends(require_token)) -> dict[str, Any]:
        try:
            return _plain(actions_api().resolve(incident_id))
        except EngineeringAgentError as exc:
            raise chat_error(exc) from exc

    @app.get("/v1/teams")
    def teams(_: None = Depends(require_token)) -> dict[str, object]:
        if runtime.teams_status is None:
            return {
                "connected": False,
                "watching": False,
                "user_code": "",
                "verification_uri": "",
                "detail": "Teams watcher is not running.",
            }
        return runtime.teams_status()

    @app.post("/v1/teams/watching")
    def teams_watching(body: TeamsWatchIn, _: None = Depends(require_token)) -> dict[str, object]:
        if runtime.teams_watching is None:
            raise HTTPException(status_code=503, detail="Teams watcher is not running.")
        return runtime.teams_watching(body.enabled)

    @app.post("/v1/git/otp")
    def git_otp(body: GitCodeIn, _: None = Depends(require_token)) -> dict[str, object]:
        if runtime.finish_git is None:
            raise HTTPException(status_code=503, detail="git sign-in is not ready")
        try:
            return runtime.finish_git(body.otp)
        except EngineeringAgentError as exc:
            raise chat_error(exc) from exc

    @app.get("/v1/whoami")
    def whoami(_: None = Depends(require_token)) -> dict[str, object]:
        if runtime.whoami is None:
            return {"operator": True}
        return runtime.whoami()

    @app.post("/v1/chat")
    def chat(body: ChatIn, _: None = Depends(require_token)) -> dict[str, object]:
        if runtime.chat is None:
            raise HTTPException(status_code=503, detail="chat is not ready")
        try:
            return runtime.chat.send(body.session_id, body.message, body.role)
        except EngineeringAgentError as exc:
            raise chat_error(exc) from exc

    @app.post("/v1/chat/decision")
    def decision(body: DecisionIn, _: None = Depends(require_token)) -> dict[str, object]:
        if runtime.chat is None:
            raise HTTPException(status_code=503, detail="chat is not ready")
        try:
            return runtime.chat.decide(body.session_id, body.approved)
        except EngineeringAgentError as exc:
            raise chat_error(exc) from exc

    return app


def _plain(row: dict[str, Any]) -> dict[str, Any]:
    plain: dict[str, Any] = {}
    for key, value in row.items():
        if value is None or isinstance(value, (str, int, float, bool)):
            plain[key] = value
        elif hasattr(value, "isoformat"):
            plain[key] = value.isoformat()
        else:
            plain[key] = str(value)
    return plain
