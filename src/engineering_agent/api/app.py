"""Local HTTP delivery. Business rules stay in services."""

from __future__ import annotations

import secrets
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from fastapi import Cookie, Depends, FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from engineering_agent.core.config import Settings
from engineering_agent.core.errors import (
    EngineeringAgentError,
    IntegrationAuthError,
    InvalidRequest,
    NotFound,
)

CHAT_PAGE = Path(__file__).with_name("chat.html").read_text(encoding="utf-8")
GIT_PAGE = Path(__file__).with_name("git.html").read_text(encoding="utf-8")
TEAMS_PAGE = Path(__file__).with_name("teams.html").read_text(encoding="utf-8")
COOKIE = "engineering_agent"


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


class ChatIn(BaseModel):
    message: str
    session_id: str | None = None
    role: str = "engineer"


class DecisionIn(BaseModel):
    session_id: str
    approved: bool


class GitCodeIn(BaseModel):
    otp: str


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

    @app.get("/v1/teams")
    def teams(_: None = Depends(require_token)) -> dict[str, object]:
        if runtime.teams_status is None:
            return {
                "connected": False,
                "user_code": "",
                "verification_uri": "",
                "detail": "Teams watcher is not running.",
            }
        return runtime.teams_status()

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
