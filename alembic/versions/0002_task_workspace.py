"""Expose a task's workspace to the worker without bypassing row security."""

from __future__ import annotations

from alembic import op

revision = "0002_task_workspace"
down_revision = "0001_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE OR REPLACE FUNCTION task_workspace(task uuid) RETURNS uuid
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = public AS $$
          SELECT workspace_id FROM tasks WHERE id = task;
        $$
        """
    )
    op.execute("GRANT EXECUTE ON FUNCTION task_workspace(uuid) TO agent_app")


def downgrade() -> None:
    op.execute("DROP FUNCTION IF EXISTS task_workspace(uuid)")
