"""Local HTTP delivery. Business rules stay in services."""

from __future__ import annotations

import secrets
from collections.abc import Callable
from dataclasses import dataclass

from fastapi import Depends, FastAPI, Header, HTTPException

from engineering_agent.core.config import Settings


@dataclass
class Runtime:
    settings: Settings
    token: str
    whoami: Callable[[], dict[str, object]] | None = None


def create_app(runtime: Runtime) -> FastAPI:
    app = FastAPI(title="Engineering Agent", docs_url="/docs", redoc_url=None)
    app.state.runtime = runtime

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    def require_token(authorization: str | None = Header(default=None)) -> None:
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="missing token")
        presented = authorization.removeprefix("Bearer ").strip()
        if not secrets.compare_digest(presented, runtime.token):
            raise HTTPException(status_code=401, detail="invalid token")

    @app.get("/v1/whoami")
    def whoami(_: None = Depends(require_token)) -> dict[str, object]:
        if runtime.whoami is None:
            return {"operator": True}
        return runtime.whoami()

    return app
