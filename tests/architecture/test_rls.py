"""Every table that carries a workspace id must force row-level security."""

from __future__ import annotations

import os

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def migrated_database() -> str:
    migration_url = os.environ.get(
        "AGENT_MIGRATION_DATABASE_URL",
        "postgresql+psycopg://agent:agent@127.0.0.1:5432/engineering_agent",
    )
    os.environ["AGENT_MIGRATION_DATABASE_URL"] = migration_url
    command.upgrade(Config("alembic.ini"), "head")
    return migration_url


def test_workspace_tables_have_a_policy(migrated_database: str) -> None:
    engine = create_engine(migrated_database)
    with engine.connect() as connection:
        missing = (
            connection.execute(
                text(
                    """
                SELECT cls.relname
                FROM pg_class AS cls
                JOIN pg_namespace AS namespace ON namespace.oid = cls.relnamespace
                JOIN pg_attribute AS attribute ON attribute.attrelid = cls.oid
                WHERE namespace.nspname = 'public'
                  AND cls.relkind = 'r'
                  AND attribute.attname = 'workspace_id'
                  AND NOT attribute.attisdropped
                  AND (
                    NOT cls.relrowsecurity
                    OR NOT cls.relforcerowsecurity
                    OR NOT EXISTS (
                      SELECT 1 FROM pg_policy AS policy WHERE policy.polrelid = cls.oid
                    )
                  )
                ORDER BY cls.relname
                """
                )
            )
            .scalars()
            .all()
        )
    assert list(missing) == []
