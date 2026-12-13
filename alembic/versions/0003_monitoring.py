"""Durable hourly monitoring runs, incidents, and notifications.

schema.sql, which 0001 loads, already holds these objects, so a fresh database
reaches this revision with them in place. Every statement is safe to repeat.
"""

from __future__ import annotations

from alembic import op

revision = "0003_monitoring"
down_revision = "0002_task_workspace"
branch_labels = None
depends_on = None

_TABLES = """
CREATE TABLE IF NOT EXISTS monitoring_schedules (
  workspace_id uuid PRIMARY KEY REFERENCES workspaces(id) ON DELETE CASCADE,
  enabled boolean NOT NULL DEFAULT true,
  interval_seconds integer NOT NULL DEFAULT 3600,
  timezone text NOT NULL DEFAULT 'UTC',
  grafana_enabled boolean NOT NULL DEFAULT true,
  graylog_enabled boolean NOT NULL DEFAULT true,
  sentry_enabled boolean NOT NULL DEFAULT true,
  notify_summary boolean NOT NULL DEFAULT false,
  notify_min_severity text NOT NULL DEFAULT 'medium',
  services jsonb NOT NULL DEFAULT '[]'::jsonb,
  sentry_projects jsonb NOT NULL DEFAULT '[]'::jsonb,
  sentry_project_cap integer NOT NULL DEFAULT 10,
  thresholds jsonb NOT NULL DEFAULT '{}'::jsonb,
  next_due_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS monitoring_runs (
  id uuid PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  slot timestamptz NOT NULL,
  status text NOT NULL,
  attempts integer NOT NULL DEFAULT 0,
  available_at timestamptz NOT NULL DEFAULT now(),
  locked_at timestamptz,
  started_at timestamptz,
  finished_at timestamptz,
  grafana_error text NOT NULL DEFAULT '',
  graylog_error text NOT NULL DEFAULT '',
  sentry_error text NOT NULL DEFAULT '',
  summary text NOT NULL DEFAULT '',
  UNIQUE (workspace_id, slot)
);

CREATE TABLE IF NOT EXISTS monitoring_findings (
  id uuid PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  run_id uuid NOT NULL REFERENCES monitoring_runs(id) ON DELETE CASCADE,
  source text NOT NULL,
  service text NOT NULL DEFAULT '',
  signature text NOT NULL,
  severity text NOT NULL,
  summary text NOT NULL,
  detail text NOT NULL DEFAULT '',
  current_count integer NOT NULL DEFAULT 0,
  previous_count integer NOT NULL DEFAULT 0,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS incidents (
  id uuid PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  fingerprint text NOT NULL,
  service text NOT NULL DEFAULT '',
  severity text NOT NULL,
  title text NOT NULL,
  description text NOT NULL DEFAULT '',
  status text NOT NULL,
  first_detected_at timestamptz NOT NULL,
  last_detected_at timestamptz NOT NULL,
  resolved_at timestamptz,
  hypothesis text NOT NULL DEFAULT '',
  actions jsonb NOT NULL DEFAULT '[]'::jsonb
);

CREATE UNIQUE INDEX IF NOT EXISTS incidents_open_fingerprint
  ON incidents (workspace_id, fingerprint)
  WHERE status <> 'resolved';

CREATE TABLE IF NOT EXISTS incident_events (
  id uuid PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  incident_id uuid NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
  status text NOT NULL,
  severity text NOT NULL,
  note text NOT NULL DEFAULT '',
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS incident_evidence (
  workspace_id uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  incident_id uuid NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
  finding_id uuid NOT NULL REFERENCES monitoring_findings(id) ON DELETE CASCADE,
  PRIMARY KEY (incident_id, finding_id)
);

CREATE TABLE IF NOT EXISTS monitoring_reports (
  id uuid PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  run_id uuid REFERENCES monitoring_runs(id) ON DELETE CASCADE,
  incident_id uuid REFERENCES incidents(id) ON DELETE CASCADE,
  body text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS notification_history (
  id uuid PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  incident_id uuid REFERENCES incidents(id) ON DELETE CASCADE,
  reason text NOT NULL,
  channel text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (incident_id, reason, channel)
);

CREATE INDEX IF NOT EXISTS monitoring_schedules_due_idx ON monitoring_schedules (next_due_at);
CREATE INDEX IF NOT EXISTS monitoring_runs_status_idx ON monitoring_runs (status, available_at);
CREATE INDEX IF NOT EXISTS monitoring_findings_run_idx ON monitoring_findings (run_id);
CREATE INDEX IF NOT EXISTS notification_history_incident_idx ON notification_history (incident_id, reason);
"""

_RLS = """
DO $$
DECLARE
  table_name text;
BEGIN
  FOREACH table_name IN ARRAY ARRAY[
    'monitoring_schedules',
    'monitoring_runs',
    'monitoring_findings',
    'incidents',
    'incident_events',
    'incident_evidence',
    'monitoring_reports',
    'notification_history'
  ]
  LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', table_name);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', table_name);
    EXECUTE format('DROP POLICY IF EXISTS tenant_isolation ON %I', table_name);
    EXECUTE format(
      'CREATE POLICY tenant_isolation ON %I USING (workspace_id = app_current_workspace()) WITH CHECK (workspace_id = app_current_workspace())',
      table_name
    );
  END LOOP;
END
$$;
"""

_FUNCTIONS = """
CREATE OR REPLACE FUNCTION claim_next_monitor() RETURNS uuid
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public AS $$
DECLARE
  claimed uuid;
BEGIN
  SELECT id INTO claimed
  FROM monitoring_runs
  WHERE status = 'queued' AND available_at <= now()
  ORDER BY available_at
  FOR UPDATE SKIP LOCKED
  LIMIT 1;
  IF claimed IS NULL THEN
    RETURN NULL;
  END IF;
  UPDATE monitoring_runs
  SET status = 'locked', locked_at = now(), attempts = attempts + 1,
      started_at = COALESCE(started_at, now())
  WHERE id = claimed;
  RETURN claimed;
END
$$;

CREATE OR REPLACE FUNCTION reclaim_stale_monitors(cutoff timestamptz) RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public AS $$
DECLARE
  removed integer;
BEGIN
  UPDATE monitoring_runs
  SET status = 'queued', locked_at = NULL
  WHERE status = 'locked' AND locked_at IS NOT NULL AND locked_at < cutoff;
  GET DIAGNOSTICS removed = ROW_COUNT;
  RETURN removed;
END
$$;

CREATE OR REPLACE FUNCTION monitor_workspace(run uuid) RETURNS uuid
LANGUAGE sql
SECURITY DEFINER
SET search_path = public AS $$
  SELECT workspace_id FROM monitoring_runs WHERE id = run;
$$;
"""


def upgrade() -> None:
    op.execute(_TABLES)
    op.execute(_RLS)
    op.execute(_FUNCTIONS)
    op.execute("GRANT EXECUTE ON FUNCTION claim_next_monitor() TO agent_app")
    op.execute("GRANT EXECUTE ON FUNCTION reclaim_stale_monitors(timestamptz) TO agent_app")
    op.execute("GRANT EXECUTE ON FUNCTION monitor_workspace(uuid) TO agent_app")
    op.execute(
        """
        GRANT SELECT, INSERT, UPDATE, DELETE ON
          monitoring_schedules, monitoring_runs, monitoring_findings, incidents,
          incident_events, incident_evidence, monitoring_reports, notification_history
        TO agent_app
        """
    )


def downgrade() -> None:
    op.execute("DROP FUNCTION IF EXISTS monitor_workspace(uuid)")
    op.execute("DROP FUNCTION IF EXISTS reclaim_stale_monitors(timestamptz)")
    op.execute("DROP FUNCTION IF EXISTS claim_next_monitor()")
    for name in (
        "notification_history",
        "monitoring_reports",
        "incident_evidence",
        "incident_events",
        "incidents",
        "monitoring_findings",
        "monitoring_runs",
        "monitoring_schedules",
    ):
        op.execute(f"DROP TABLE IF EXISTS {name} CASCADE")
