"""Load the versioned schema. New workspace tables need a policy; see schema.sql."""

from __future__ import annotations

from pathlib import Path

from alembic import op

revision = "0001_schema"
down_revision = None
branch_labels = None
depends_on = None


def _split_sql(script: str) -> list[str]:
    parts: list[str] = []
    buffer: list[str] = []
    in_dollar = False
    for line in script.splitlines():
        if line.count("$$") % 2 == 1:
            in_dollar = not in_dollar
        buffer.append(line)
        if not in_dollar and line.rstrip().endswith(";"):
            statement = "\n".join(buffer).strip()
            if statement:
                parts.append(statement)
            buffer = []
    leftover = "\n".join(buffer).strip()
    if leftover:
        raise RuntimeError("schema.sql has an unterminated statement")
    return parts


def upgrade() -> None:
    schema = Path(__file__).resolve().parents[1] / "schema.sql"
    for statement in _split_sql(schema.read_text(encoding="utf-8")):
        op.execute(statement)


def downgrade() -> None:
    op.execute("DROP SCHEMA public CASCADE")
    op.execute("CREATE SCHEMA public")
