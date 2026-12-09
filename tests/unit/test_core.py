"""Configuration, redaction, encryption, and the local HTTP boundary."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from engineering_agent.api.app import Runtime, create_app
from engineering_agent.core.config import Settings
from engineering_agent.core.redaction import REDACTED, redact_text
from engineering_agent.domain.enums import WorkspaceKind
from engineering_agent.domain.policy import ensure_model_storage_allowed
from engineering_agent.llm.catalog import GROK_4_7, OPENAI_COMPATIBLE, SERVER_STATE_DEMO
from engineering_agent.secrets.cipher import Cipher

SECRET = "AKIAIOSFODNN7EXAMPLE"


def test_bind_host_rejects_public_interfaces() -> None:
    with pytest.raises(ValidationError):
        Settings(bind_host="0.0.0.0")


def test_health_and_local_token() -> None:
    app = create_app(Runtime(settings=Settings(), token="local-token"))
    client = TestClient(app)
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/v1/whoami").status_code == 401
    authed = client.get("/v1/whoami", headers={"Authorization": "Bearer local-token"})
    assert authed.status_code == 200
    assert authed.json()["operator"] is True


class _FakeChat:
    def send(self, session_id: str | None, message: str, role: str) -> dict[str, object]:
        _ = (session_id, message, role)
        return {"session_id": "s1", "reply": "pong", "notices": [], "approval": None}

    def decide(self, session_id: str, approved: bool) -> dict[str, object]:
        _ = approved
        return {"session_id": session_id, "reply": "done", "notices": [], "approval": None}


def test_browser_chat_uses_the_page_cookie() -> None:
    app = create_app(Runtime(settings=Settings(), token="local-token", chat=_FakeChat()))
    anon = TestClient(app)
    assert anon.post("/v1/chat", json={"message": "hi"}).status_code == 401
    browser = TestClient(app)
    page = browser.get("/")
    assert page.status_code == 200
    assert "Engineering agent" in page.text
    git_page = browser.get("/git")
    assert git_page.status_code == 200
    assert "GitLab code" in git_page.text
    reply = browser.post("/v1/chat", json={"message": "hi", "role": "engineer"})
    assert reply.status_code == 200
    assert reply.json()["reply"] == "pong"


def test_cipher_round_trip() -> None:
    cipher = Cipher(b"k" * 32)
    ciphertext, nonce = cipher.encrypt("super-secret-token")
    assert b"super-secret-token" not in ciphertext
    assert cipher.decrypt(ciphertext, nonce) == "super-secret-token"


@pytest.mark.parametrize(
    "raw",
    [
        "Authorization: Bearer abcdefghijklmnop",
        "PRIVATE-TOKEN: glpat-secret",
        "xai-abcdefghijklmnopqrstuvwxyz",
        "sk-abcdefghijklmnopqrstuvwxyz",
        SECRET,
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk",
        "password=hunter2",
    ],
)
def test_redaction_patterns(raw: str) -> None:
    hidden = redact_text(raw)
    assert REDACTED in hidden
    assert "hunter2" not in hidden
    assert SECRET not in hidden
    assert "abcdefghijklmnop" not in hidden


def test_company_workspace_rejects_server_side_models() -> None:
    with pytest.raises(Exception, match="server-side"):
        ensure_model_storage_allowed(
            kind=WorkspaceKind.company,
            allow_storage=False,
            model=SERVER_STATE_DEMO,
        )
    ensure_model_storage_allowed(kind=WorkspaceKind.company, allow_storage=False, model=GROK_4_7)
    ensure_model_storage_allowed(
        kind=WorkspaceKind.company, allow_storage=False, model=OPENAI_COMPATIBLE
    )


def test_schema_lists_rls_for_workspace_tables() -> None:
    from pathlib import Path

    source = Path("alembic/schema.sql").read_text(encoding="utf-8")
    for name in (
        "secrets",
        "tasks",
        "tool_executions",
        "knowledge_chunks",
        "knowledge_documents",
        "audit_events",
        "approval_requests",
    ):
        assert f"CREATE TABLE {name}" in source
    assert "ENABLE ROW LEVEL SECURITY" in source
    assert "FORCE ROW LEVEL SECURITY" in source
    assert "audit_events are append-only" in source
