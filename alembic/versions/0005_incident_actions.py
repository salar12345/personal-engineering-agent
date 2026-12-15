"""Hand-off, investigation and resolve runs started from an incident."""

from __future__ import annotations

from alembic import op

revision = "0005_incident_actions"
down_revision = "0004_incident_tasks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # schema.sql (loaded by 0001) already has this table on a fresh database.
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS incident_actions (
          id uuid PRIMARY KEY,
          workspace_id uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
          incident_id uuid NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
          kind text NOT NULL CHECK (kind IN ('handoff', 'investigate', 'resolve')),
          status text NOT NULL CHECK (status IN ('running', 'done', 'no_change', 'failed')),
          summary text NOT NULL DEFAULT '',
          result text NOT NULL DEFAULT '',
          link text NOT NULL DEFAULT '',
          branch text NOT NULL DEFAULT '',
          commit_sha text NOT NULL DEFAULT '',
          created_at timestamptz NOT NULL DEFAULT now(),
          finished_at timestamptz
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS incident_actions_incident "
        "ON incident_actions (incident_id, created_at DESC)"
    )
    op.execute("ALTER TABLE incident_actions ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE incident_actions FORCE ROW LEVEL SECURITY")
    op.execute("DROP POLICY IF EXISTS tenant_isolation ON incident_actions")
    op.execute(
        "CREATE POLICY tenant_isolation ON incident_actions "
        "USING (workspace_id = app_current_workspace()) "
        "WITH CHECK (workspace_id = app_current_workspace())"
    )
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON incident_actions TO agent_app")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS incident_actions")
