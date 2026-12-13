"""Each incident carries a follow-up task that stays open until it is handed to a developer."""

from __future__ import annotations

from alembic import op

revision = "0004_incident_tasks"
down_revision = "0003_monitoring"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE incidents
          ADD COLUMN IF NOT EXISTS task_status text NOT NULL DEFAULT 'open'
            CHECK (task_status IN ('open', 'handed_off', 'dismissed')),
          ADD COLUMN IF NOT EXISTS assignee text NOT NULL DEFAULT '',
          ADD COLUMN IF NOT EXISTS task_ref text NOT NULL DEFAULT '',
          ADD COLUMN IF NOT EXISTS task_note text NOT NULL DEFAULT '',
          ADD COLUMN IF NOT EXISTS handed_off_at timestamptz
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS incidents_open_tasks ON incidents (workspace_id) WHERE task_status = 'open'"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS incidents_open_tasks")
    op.execute(
        """
        ALTER TABLE incidents
          DROP COLUMN IF EXISTS handed_off_at,
          DROP COLUMN IF EXISTS task_note,
          DROP COLUMN IF EXISTS task_ref,
          DROP COLUMN IF EXISTS assignee,
          DROP COLUMN IF EXISTS task_status
        """
    )
