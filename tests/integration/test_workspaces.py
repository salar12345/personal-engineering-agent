"""Postgres checks for encryption, RLS, deletion, and retention."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text

from engineering_agent.application.knowledge import HashEmbedder
from engineering_agent.application.services import (
    KnowledgeService,
    RetentionService,
    SecretService,
    WorkspaceService,
)
from engineering_agent.composition import AppContext, assign_model, assigned_model, seed
from engineering_agent.core.config import Settings
from engineering_agent.core.errors import ProviderStorageForbidden, SecretNotFound
from engineering_agent.domain.enums import Role, WorkspaceKind
from engineering_agent.llm.catalog import GROK_4_7, SERVER_STATE_DEMO
from engineering_agent.persistence.repositories.tasks import SqlTaskStore
from engineering_agent.persistence.session import make_session_factory, unit_of_work
from engineering_agent.secrets.cipher import Cipher

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def settings(tmp_path_factory: pytest.TempPathFactory) -> Settings:
    root = tmp_path_factory.mktemp("agent")
    database_url = os.environ.get(
        "AGENT_DATABASE_URL",
        "postgresql+psycopg://agent_app:agent_app@127.0.0.1:5432/engineering_agent",
    )
    migration_url = os.environ.get(
        "AGENT_MIGRATION_DATABASE_URL",
        "postgresql+psycopg://agent:agent@127.0.0.1:5432/engineering_agent",
    )
    os.environ["AGENT_MIGRATION_DATABASE_URL"] = migration_url
    config = Config("alembic.ini")
    command.upgrade(config, "head")
    return Settings(
        database_url=database_url,
        migration_database_url=migration_url,
        config_dir=root / "config",
        data_dir=root / "data",
        state_dir=root / "state",
    )


def test_workspaces_are_isolated_and_secrets_are_ciphertext(settings: Settings) -> None:
    settings.paths.ensure()
    cipher = Cipher(b"1" * 32)
    factory = make_session_factory(create_engine(settings.database_url))
    actor = uuid4()
    workspaces = WorkspaceService(factory, settings.paths, actor)
    secrets = SecretService(factory, cipher, actor)
    suffix = uuid4().hex[:8]
    left = workspaces.create(f"Company A {suffix}", WorkspaceKind.company)
    right = workspaces.create(f"Company B {suffix}", WorkspaceKind.company)
    token = "super-secret-token"
    secrets.set_secret(left.id, "llm", token)
    stored = secrets.ciphertext(left.id, "llm")
    assert token.encode() not in stored
    assert secrets.reveal(left.id, "llm") == token
    with pytest.raises(SecretNotFound):
        secrets.reveal(right.id, "llm")
    owner = create_engine(settings.migration_database_url)
    with owner.connect() as connection:
        rows = (
            connection.execute(
                text("SELECT metadata::text FROM audit_events WHERE workspace_id = :id"),
                {"id": left.id},
            )
            .scalars()
            .all()
        )
    assert rows
    assert token not in " ".join(rows)
    directory = settings.paths.workspace_dir(str(left.id))
    assert directory.exists()
    workspaces.delete(left.id)
    assert not directory.exists()
    with owner.connect() as connection:
        remaining = connection.execute(
            text("SELECT count(*) FROM workspaces WHERE id = :id"), {"id": left.id}
        ).scalar_one()
        other = connection.execute(
            text("SELECT count(*) FROM workspaces WHERE id = :id"), {"id": right.id}
        ).scalar_one()
    assert remaining == 0
    assert other == 1


def test_rls_hides_other_workspace_rows(settings: Settings) -> None:
    factory = make_session_factory(create_engine(settings.database_url))
    with unit_of_work(factory, operator=True) as session:
        rows = session.execute(text("SELECT id FROM workspaces")).all()
    assert rows
    foreign = rows[0][0]
    with unit_of_work(factory, workspace_id=uuid4()) as session:
        visible = session.execute(text("SELECT count(*) FROM secrets")).scalar_one()
        wrong_workspace = session.execute(
            text("SELECT count(*) FROM workspaces WHERE id = :id"),
            {"id": foreign},
        ).scalar_one()
    assert visible == 0
    assert wrong_workspace == 0


def test_knowledge_retrieval_respects_scope(settings: Settings, tmp_path: Path) -> None:
    factory = make_session_factory(create_engine(settings.database_url))
    service = KnowledgeService(factory, settings.paths, HashEmbedder())
    personal = tmp_path / "personal.md"
    personal.write_text("personal engineering preference for small pull requests", encoding="utf-8")
    company = tmp_path / "company.md"
    company.write_text("company payment service uses postgres", encoding="utf-8")
    actor = uuid4()
    workspaces = WorkspaceService(factory, settings.paths, actor)
    suffix = uuid4().hex[:8]
    first = workspaces.create(f"Knowledge A {suffix}", WorkspaceKind.company)
    second = workspaces.create(f"Knowledge B {suffix}", WorkspaceKind.company)
    service.ingest_file(personal, workspace_id=None, title="preferences")
    service.ingest_file(company, workspace_id=first.id, title="payments")
    found = " ".join(service.search(first.id, "payment postgres preference"))
    hidden = " ".join(service.search(second.id, "payment postgres preference"))
    assert "payment" in found
    assert "preference" in found
    assert "payment" not in hidden
    assert "preference" in hidden
    workspaces.delete(first.id)
    owner = create_engine(settings.migration_database_url)
    with owner.connect() as connection:
        leftover = connection.execute(
            text("SELECT count(*) FROM knowledge_documents WHERE workspace_id = :id"),
            {"id": first.id},
        ).scalar_one()
    assert leftover == 0


def test_retention_clears_payloads_and_can_purge_old_audit(settings: Settings) -> None:
    engine = create_engine(settings.migration_database_url)
    workspace_id = uuid4()
    old = datetime.now(UTC) - timedelta(days=40)
    recent = datetime.now(UTC)
    with engine.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO workspaces (id, name, slug, kind, status)
                VALUES (:id, 'Retention', :slug, 'company', 'active')
                """
            ),
            {"id": workspace_id, "slug": f"retention-{workspace_id.hex[:8]}"},
        )
        connection.execute(
            text(
                """
                INSERT INTO workspace_policies (workspace_id, payload_retention_days)
                VALUES (:id, 30)
                """
            ),
            {"id": workspace_id},
        )
        connection.execute(
            text(
                """
                INSERT INTO tasks (
                  id, workspace_id, role, title, request, status, checkpoint, model_snapshot, binding
                ) VALUES (
                  :id, :workspace_id, 'engineer', 't', 'r', 'completed', '{}'::jsonb, '{}'::jsonb, '{}'::jsonb
                )
                """
            ),
            {"id": workspace_id, "workspace_id": workspace_id},
        )
        connection.execute(
            text(
                """
                INSERT INTO tool_executions (
                  id, task_id, workspace_id, step_index, tool_name, permission,
                  arguments_redacted, result_redacted, success, created_at
                ) VALUES (
                  :id, :task_id, :workspace_id, 0, 'fixture_lookup', 'read',
                  '{"key": "secret"}'::jsonb, '{"text": "secret"}'::jsonb, true, :created_at
                )
                """
            ),
            {
                "id": uuid4(),
                "task_id": workspace_id,
                "workspace_id": workspace_id,
                "created_at": old,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO audit_events (id, workspace_id, action, target_type, target_id, created_at)
                VALUES (:id, :workspace_id, 'tool', 'task', 'task', :created_at)
                """
            ),
            {"id": uuid4(), "workspace_id": workspace_id, "created_at": recent},
        )
    retention = RetentionService(make_session_factory(create_engine(settings.database_url)))
    assert retention.expire_payloads(datetime.now(UTC)) >= 1
    with engine.connect() as connection:
        payload = connection.execute(
            text("SELECT result_redacted::text FROM tool_executions WHERE workspace_id = :id"),
            {"id": workspace_id},
        ).scalar_one()
        audit_count = connection.execute(
            text("SELECT count(*) FROM audit_events WHERE workspace_id = :id"),
            {"id": workspace_id},
        ).scalar_one()
    assert "secret" not in payload
    assert audit_count == 1


def test_model_assignment_is_stored_and_company_storage_is_rejected(settings: Settings) -> None:
    settings.paths.ensure()
    factory = make_session_factory(create_engine(settings.database_url))
    with unit_of_work(factory, operator=True) as session:
        seed(session)
    cipher = Cipher(b"2" * 32)
    actor = uuid4()
    workspaces = WorkspaceService(factory, settings.paths, actor)
    workspace = workspaces.create(f"Models {uuid4().hex[:8]}", WorkspaceKind.company)
    context = AppContext(
        settings=settings,
        cipher=cipher,
        token="token",
        workspaces=workspaces,
        secrets=SecretService(factory, cipher, actor),
        knowledge=KnowledgeService(factory, settings.paths, HashEmbedder()),
        retention=RetentionService(factory),
        tasks=SqlTaskStore(factory),
        session_factory=factory,
    )
    assign_model(context, workspace.id, Role.engineer, GROK_4_7)
    assert assigned_model(context, workspace.id, Role.engineer).model_key == "grok-4.7"
    with pytest.raises(ProviderStorageForbidden):
        assign_model(context, workspace.id, Role.engineer, SERVER_STATE_DEMO)
