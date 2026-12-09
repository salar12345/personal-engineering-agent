"""Sessions for the restricted app role. Each transaction sets the workspace scope."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from uuid import UUID

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from engineering_agent.core.config import Settings


def make_engine(url: str) -> Engine:
    return create_engine(url, future=True)


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False, future=True)


def bind_scope(
    session: Session, *, workspace_id: UUID | None = None, operator: bool = False
) -> None:
    if operator:
        value = "*"
    elif workspace_id is None:
        value = ""
    else:
        value = str(workspace_id)
    session.execute(text("SELECT set_config('app.workspace_id', :value, true)"), {"value": value})


@contextmanager
def unit_of_work(
    factory: sessionmaker[Session],
    *,
    workspace_id: UUID | None = None,
    operator: bool = False,
) -> Iterator[Session]:
    session = factory()
    try:
        bind_scope(session, workspace_id=workspace_id, operator=operator)
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def migration_engine(settings: Settings) -> Engine:
    return make_engine(settings.migration_database_url)
