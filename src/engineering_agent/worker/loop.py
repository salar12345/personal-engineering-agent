"""Claim queued work. Stale locks go back to queued through a definer function."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from engineering_agent.persistence.session import unit_of_work


def reclaim_stale(
    factory: sessionmaker[Session], *, older_than: timedelta = timedelta(minutes=15)
) -> int:
    cutoff = datetime.now(UTC) - older_than
    with unit_of_work(factory, operator=True) as session:
        value = session.execute(
            text("SELECT reclaim_stale_tasks(:cutoff)"), {"cutoff": cutoff}
        ).scalar_one()
        return int(value)


def claim_next(session: Session) -> UUID | None:
    value = session.execute(text("SELECT claim_next_job()")).scalar_one()
    if value is None:
        return None
    return UUID(str(value))
