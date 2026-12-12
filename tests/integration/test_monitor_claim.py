"""A monitoring run is claimed once, and a stale lock can be claimed again."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text

from engineering_agent.application.services import WorkspaceService
from engineering_agent.core.config import Settings
from engineering_agent.domain.enums import WorkspaceKind
from engineering_agent.persistence.repositories.monitoring import MonitorRepository
from engineering_agent.persistence.session import make_session_factory, unit_of_work

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def settings(tmp_path_factory: pytest.TempPathFactory) -> Settings:
    root = tmp_path_factory.mktemp("monitor")
    database_url = os.environ.get(
        "AGENT_DATABASE_URL",
        "postgresql+psycopg://agent_app:agent_app@127.0.0.1:5432/engineering_agent",
    )
    migration_url = os.environ.get(
        "AGENT_MIGRATION_DATABASE_URL",
        "postgresql+psycopg://agent:agent@127.0.0.1:5432/engineering_agent",
    )
    os.environ["AGENT_MIGRATION_DATABASE_URL"] = migration_url
    command.upgrade(Config("alembic.ini"), "head")
    return Settings(
        database_url=database_url,
        migration_database_url=migration_url,
        config_dir=root / "config",
        data_dir=root / "data",
        state_dir=root / "state",
    )


def test_a_run_is_claimed_once_and_a_stale_lock_returns(settings: Settings) -> None:
    settings.paths.ensure()
    factory = make_session_factory(create_engine(settings.database_url))
    workspaces = WorkspaceService(factory, settings.paths, uuid4())
    workspace = workspaces.create(f"Monitor {uuid4().hex[:8]}", WorkspaceKind.personal)
    repository = MonitorRepository()
    now = datetime.now(UTC).replace(microsecond=0)
    due = datetime(2000, 1, 1, tzinfo=UTC)
    with unit_of_work(factory, workspace_id=workspace.id) as session:
        repository.ensure_schedule(session, workspace.id, now)
        run_id = repository.enqueue(session, workspace.id, now, due)
    assert run_id is not None
    with unit_of_work(factory, operator=True) as session:
        first = repository.claim(session)
    assert first == run_id
    with unit_of_work(factory, workspace_id=workspace.id) as session:
        assert repository.lock_run(session, workspace.id, run_id) is False
    owner = create_engine(settings.migration_database_url)
    with owner.begin() as connection:
        connection.execute(
            text("UPDATE monitoring_runs SET locked_at = :locked WHERE id = :id"),
            {"locked": now - timedelta(hours=1), "id": run_id},
        )
    with unit_of_work(factory, operator=True) as session:
        reclaimed = repository.reclaim(session, datetime.now(UTC) - timedelta(minutes=15))
        again = repository.claim(session)
    assert reclaimed >= 1
    assert again == run_id
