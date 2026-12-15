-- Checklist for later migrations:
-- 1. Every table with workspace_id gets ENABLE and FORCE ROW LEVEL SECURITY and a policy.
-- 2. Knowledge tables keep the personal-scope policy.
-- 3. audit_events stays append-only for the app role.
-- 4. Never add a plaintext secret column.

CREATE EXTENSION IF NOT EXISTS vector;

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'agent_app') THEN
    CREATE ROLE agent_app LOGIN PASSWORD 'agent_app' NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'agent_retention') THEN
    CREATE ROLE agent_retention LOGIN PASSWORD 'agent_retention' NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE;
  END IF;
END
$$;

GRANT USAGE ON SCHEMA public TO agent_app, agent_retention;

CREATE OR REPLACE FUNCTION app_current_workspace() RETURNS uuid
LANGUAGE sql STABLE AS $$
  SELECT CASE
    WHEN current_setting('app.workspace_id', true) ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
    THEN current_setting('app.workspace_id', true)::uuid
    ELSE NULL
  END
$$;

CREATE TABLE users (
  id uuid PRIMARY KEY,
  display_name text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE workspaces (
  id uuid PRIMARY KEY,
  name text NOT NULL,
  slug text NOT NULL UNIQUE,
  kind text NOT NULL,
  status text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  deleted_at timestamptz
);

CREATE TABLE workspace_policies (
  workspace_id uuid PRIMARY KEY REFERENCES workspaces(id) ON DELETE CASCADE,
  permission_ceiling text NOT NULL DEFAULT 'read',
  allow_server_side_llm_storage boolean NOT NULL DEFAULT false,
  max_tool_result_bytes integer NOT NULL DEFAULT 32000,
  payload_retention_days integer NOT NULL DEFAULT 30
);

CREATE TABLE llm_providers (
  id uuid PRIMARY KEY,
  key text NOT NULL UNIQUE
);

CREATE TABLE llm_models (
  id uuid PRIMARY KEY,
  provider_id uuid NOT NULL REFERENCES llm_providers(id),
  model_key text NOT NULL,
  wire_protocol text NOT NULL,
  tool_calling text NOT NULL,
  structured_output text NOT NULL,
  vision boolean NOT NULL,
  reasoning boolean NOT NULL,
  parallel_tool_calls boolean NOT NULL,
  requires_server_state boolean NOT NULL,
  context_window integer NOT NULL,
  max_output_tokens integer NOT NULL,
  base_url text NOT NULL,
  UNIQUE (provider_id, model_key)
);

CREATE TABLE workspace_model_assignments (
  id uuid PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  role text NOT NULL,
  model_id uuid NOT NULL REFERENCES llm_models(id),
  temperature double precision NOT NULL DEFAULT 0.2,
  max_output_tokens integer,
  UNIQUE (workspace_id, role)
);

CREATE TABLE integrations (
  id uuid PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  kind text NOT NULL,
  name text NOT NULL,
  base_url text NOT NULL,
  status text NOT NULL,
  settings jsonb NOT NULL DEFAULT '{}'::jsonb,
  UNIQUE (workspace_id, kind, name)
);

CREATE TABLE secrets (
  id uuid PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  integration_id uuid REFERENCES integrations(id) ON DELETE CASCADE,
  purpose text NOT NULL,
  ciphertext bytea NOT NULL,
  nonce bytea NOT NULL,
  key_version integer NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  rotated_at timestamptz
);

CREATE TABLE repository_allowances (
  id uuid PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  integration_id uuid NOT NULL REFERENCES integrations(id) ON DELETE CASCADE,
  external_id text NOT NULL,
  name text NOT NULL,
  clone_url text,
  enabled boolean NOT NULL DEFAULT true,
  extra_commands jsonb NOT NULL DEFAULT '[]'::jsonb,
  UNIQUE (integration_id, external_id)
);

CREATE TABLE agent_profiles (
  role text PRIMARY KEY,
  version integer NOT NULL,
  system_prompt text NOT NULL,
  tool_allowlist jsonb NOT NULL,
  output_schema_name text NOT NULL,
  permission_ceiling text NOT NULL
);

CREATE TABLE tasks (
  id uuid PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  role text NOT NULL,
  title text NOT NULL,
  request text NOT NULL,
  status text NOT NULL,
  plan jsonb,
  checkpoint jsonb NOT NULL DEFAULT '{}'::jsonb,
  checkpoint_version integer NOT NULL DEFAULT 1,
  model_snapshot jsonb NOT NULL,
  binding jsonb NOT NULL DEFAULT '{}'::jsonb,
  report jsonb,
  error_class text,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  completed_at timestamptz
);

CREATE TABLE task_steps (
  id uuid PRIMARY KEY,
  task_id uuid NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  workspace_id uuid NOT NULL,
  position integer NOT NULL,
  kind text NOT NULL,
  status text NOT NULL,
  error_class text,
  started_at timestamptz,
  finished_at timestamptz
);

CREATE TABLE tool_executions (
  id uuid PRIMARY KEY,
  task_step_id uuid REFERENCES task_steps(id) ON DELETE CASCADE,
  task_id uuid NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  workspace_id uuid NOT NULL,
  step_index integer NOT NULL,
  tool_name text NOT NULL,
  permission text NOT NULL,
  arguments_redacted jsonb NOT NULL,
  result_redacted jsonb NOT NULL,
  success boolean NOT NULL,
  latency_ms integer NOT NULL DEFAULT 0,
  error_class text,
  approved_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE approval_requests (
  id uuid PRIMARY KEY,
  workspace_id uuid NOT NULL,
  task_id uuid NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  step_index integer NOT NULL,
  tool_name text NOT NULL,
  permission text NOT NULL,
  summary text NOT NULL,
  arguments jsonb NOT NULL,
  status text NOT NULL,
  expires_at timestamptz NOT NULL,
  decided_at timestamptz
);

CREATE TABLE jobs (
  id uuid PRIMARY KEY,
  workspace_id uuid NOT NULL,
  task_id uuid NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  status text NOT NULL,
  available_at timestamptz NOT NULL DEFAULT now(),
  locked_at timestamptz,
  attempts integer NOT NULL DEFAULT 0
);

CREATE TABLE monitoring_schedules (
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

CREATE TABLE monitoring_runs (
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

CREATE TABLE monitoring_findings (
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

CREATE TABLE incidents (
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
  actions jsonb NOT NULL DEFAULT '[]'::jsonb,
  task_status text NOT NULL DEFAULT 'open'
    CHECK (task_status IN ('open', 'handed_off', 'dismissed')),
  assignee text NOT NULL DEFAULT '',
  task_ref text NOT NULL DEFAULT '',
  task_note text NOT NULL DEFAULT '',
  handed_off_at timestamptz
);

CREATE INDEX incidents_open_tasks ON incidents (workspace_id) WHERE task_status = 'open';

CREATE UNIQUE INDEX incidents_open_fingerprint
  ON incidents (workspace_id, fingerprint)
  WHERE status <> 'resolved';

CREATE TABLE incident_events (
  id uuid PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  incident_id uuid NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
  status text NOT NULL,
  severity text NOT NULL,
  note text NOT NULL DEFAULT '',
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE incident_actions (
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
);

CREATE INDEX incident_actions_incident ON incident_actions (incident_id, created_at DESC);

CREATE TABLE incident_evidence (
  workspace_id uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  incident_id uuid NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
  finding_id uuid NOT NULL REFERENCES monitoring_findings(id) ON DELETE CASCADE,
  PRIMARY KEY (incident_id, finding_id)
);

CREATE TABLE monitoring_reports (
  id uuid PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  run_id uuid REFERENCES monitoring_runs(id) ON DELETE CASCADE,
  incident_id uuid REFERENCES incidents(id) ON DELETE CASCADE,
  body text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE notification_history (
  id uuid PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  incident_id uuid REFERENCES incidents(id) ON DELETE CASCADE,
  reason text NOT NULL,
  channel text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (incident_id, reason, channel)
);

CREATE TABLE knowledge_documents (
  id uuid PRIMARY KEY,
  scope text NOT NULL,
  workspace_id uuid REFERENCES workspaces(id) ON DELETE CASCADE,
  title text NOT NULL,
  source text NOT NULL,
  content_hash text NOT NULL,
  storage_path text NOT NULL,
  embedding_model text,
  created_at timestamptz NOT NULL DEFAULT now(),
  deleted_at timestamptz,
  CONSTRAINT knowledge_scope_workspace CHECK (
    (scope = 'personal' AND workspace_id IS NULL)
    OR (scope = 'workspace' AND workspace_id IS NOT NULL)
  )
);

CREATE TABLE knowledge_chunks (
  id uuid PRIMARY KEY,
  document_id uuid NOT NULL REFERENCES knowledge_documents(id) ON DELETE CASCADE,
  scope text NOT NULL,
  workspace_id uuid,
  ordinal integer NOT NULL,
  text text NOT NULL,
  embedding vector(384) NOT NULL,
  tsv tsvector GENERATED ALWAYS AS (to_tsvector('english', coalesce(text, ''))) STORED
);

CREATE TABLE task_memories (
  id uuid PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  task_id uuid NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  summary text NOT NULL,
  promoted_document_id uuid REFERENCES knowledge_documents(id)
);

CREATE TABLE audit_events (
  id uuid PRIMARY KEY,
  workspace_id uuid,
  actor_user_id uuid,
  action text NOT NULL,
  target_type text NOT NULL,
  target_id text NOT NULL,
  metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX workspace_policies_ws_idx ON workspace_policies (workspace_id);
CREATE INDEX secrets_ws_idx ON secrets (workspace_id);
CREATE INDEX integrations_ws_idx ON integrations (workspace_id);
CREATE INDEX allowances_ws_idx ON repository_allowances (workspace_id);
CREATE INDEX assignments_ws_idx ON workspace_model_assignments (workspace_id);
CREATE INDEX tasks_ws_idx ON tasks (workspace_id);
CREATE INDEX task_steps_ws_idx ON task_steps (workspace_id);
CREATE INDEX tool_executions_ws_idx ON tool_executions (workspace_id);
CREATE INDEX tool_executions_created_idx ON tool_executions (created_at);
CREATE INDEX approvals_ws_idx ON approval_requests (workspace_id);
CREATE INDEX jobs_ws_idx ON jobs (workspace_id);
CREATE INDEX monitoring_schedules_due_idx ON monitoring_schedules (next_due_at);
CREATE INDEX monitoring_runs_status_idx ON monitoring_runs (status, available_at);
CREATE INDEX monitoring_findings_run_idx ON monitoring_findings (run_id);
CREATE INDEX notification_history_incident_idx ON notification_history (incident_id, reason);
CREATE INDEX knowledge_documents_ws_idx ON knowledge_documents (workspace_id);
CREATE INDEX knowledge_chunks_ws_idx ON knowledge_chunks (workspace_id);
CREATE INDEX knowledge_chunks_tsv_idx ON knowledge_chunks USING gin (tsv);
CREATE INDEX knowledge_chunks_embedding_idx ON knowledge_chunks USING hnsw (embedding vector_cosine_ops);
CREATE INDEX task_memories_ws_idx ON task_memories (workspace_id);
CREATE INDEX audit_events_created_idx ON audit_events (created_at);

ALTER TABLE workspaces ENABLE ROW LEVEL SECURITY;
ALTER TABLE workspaces FORCE ROW LEVEL SECURITY;
CREATE POLICY workspaces_isolation ON workspaces
  USING (
    current_setting('app.workspace_id', true) = '*'
    OR id = app_current_workspace()
  )
  WITH CHECK (
    current_setting('app.workspace_id', true) = '*'
    OR id = app_current_workspace()
  );

DO $$
DECLARE
  table_name text;
BEGIN
  FOREACH table_name IN ARRAY ARRAY[
    'workspace_policies',
    'secrets',
    'integrations',
    'repository_allowances',
    'workspace_model_assignments',
    'tasks',
    'task_steps',
    'tool_executions',
    'approval_requests',
    'jobs',
    'task_memories',
    'monitoring_schedules',
    'monitoring_runs',
    'monitoring_findings',
    'incidents',
    'incident_events',
    'incident_actions',
    'incident_evidence',
    'monitoring_reports',
    'notification_history'
  ]
  LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', table_name);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', table_name);
    EXECUTE format(
      'CREATE POLICY tenant_isolation ON %I USING (workspace_id = app_current_workspace()) WITH CHECK (workspace_id = app_current_workspace())',
      table_name
    );
  END LOOP;
END
$$;

ALTER TABLE knowledge_documents ENABLE ROW LEVEL SECURITY;
ALTER TABLE knowledge_documents FORCE ROW LEVEL SECURITY;
CREATE POLICY knowledge_documents_scope ON knowledge_documents
  USING (scope = 'personal' OR workspace_id = app_current_workspace())
  WITH CHECK (
    (scope = 'personal' AND workspace_id IS NULL)
    OR (scope = 'workspace' AND workspace_id = app_current_workspace())
  );

ALTER TABLE knowledge_chunks ENABLE ROW LEVEL SECURITY;
ALTER TABLE knowledge_chunks FORCE ROW LEVEL SECURITY;
CREATE POLICY knowledge_chunks_scope ON knowledge_chunks
  USING (scope = 'personal' OR workspace_id = app_current_workspace())
  WITH CHECK (
    (scope = 'personal' AND workspace_id IS NULL)
    OR workspace_id = app_current_workspace()
  );

ALTER TABLE audit_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE audit_events FORCE ROW LEVEL SECURITY;
CREATE POLICY audit_events_scope ON audit_events
  USING (
    current_setting('app.workspace_id', true) = '*'
    OR workspace_id IS NULL
    OR workspace_id = app_current_workspace()
  )
  WITH CHECK (
    current_setting('app.workspace_id', true) = '*'
    OR workspace_id IS NULL
    OR workspace_id = app_current_workspace()
  );

CREATE OR REPLACE FUNCTION reject_audit_mutation() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'UPDATE' THEN
    RAISE EXCEPTION 'audit_events cannot be updated';
  END IF;
  IF TG_OP = 'DELETE' AND current_user NOT IN ('agent', 'agent_retention', 'postgres') THEN
    RAISE EXCEPTION 'audit_events are append-only';
  END IF;
  RETURN OLD;
END
$$;

CREATE TRIGGER audit_events_append_only
  BEFORE UPDATE OR DELETE ON audit_events
  FOR EACH ROW EXECUTE FUNCTION reject_audit_mutation();

CREATE OR REPLACE FUNCTION delete_workspace(target uuid) RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public AS $$
BEGIN
  DELETE FROM workspaces WHERE id = target;
END
$$;

CREATE OR REPLACE FUNCTION purge_audit(before timestamptz) RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public AS $$
DECLARE
  removed integer;
BEGIN
  DELETE FROM audit_events WHERE created_at < before;
  GET DIAGNOSTICS removed = ROW_COUNT;
  RETURN removed;
END
$$;

GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO agent_app;
GRANT SELECT ON audit_events TO agent_retention;
CREATE OR REPLACE FUNCTION count_running_tasks(exclude_id uuid) RETURNS integer
LANGUAGE sql
SECURITY DEFINER
SET search_path = public AS $$
  SELECT count(*)::integer FROM tasks WHERE status = 'running' AND id <> exclude_id;
$$;

CREATE OR REPLACE FUNCTION claim_next_job() RETURNS uuid
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public AS $$
DECLARE
  job_id uuid;
  claimed uuid;
BEGIN
  SELECT id, task_id INTO job_id, claimed
  FROM jobs
  WHERE status = 'queued' AND available_at <= now()
  ORDER BY available_at
  FOR UPDATE SKIP LOCKED
  LIMIT 1;
  IF job_id IS NULL THEN
    RETURN NULL;
  END IF;
  UPDATE jobs
  SET status = 'locked', locked_at = now(), attempts = attempts + 1
  WHERE id = job_id;
  RETURN claimed;
END
$$;

CREATE OR REPLACE FUNCTION reclaim_stale_tasks(cutoff timestamptz) RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public AS $$
DECLARE
  removed integer;
BEGIN
  UPDATE tasks AS task
  SET status = 'queued'
  FROM jobs AS job
  WHERE task.id = job.task_id
    AND task.status = 'running'
    AND job.locked_at IS NOT NULL
    AND job.locked_at < cutoff;
  GET DIAGNOSTICS removed = ROW_COUNT;
  UPDATE jobs
  SET status = 'queued', locked_at = NULL
  WHERE locked_at IS NOT NULL AND locked_at < cutoff;
  RETURN removed;
END
$$;

GRANT EXECUTE ON FUNCTION delete_workspace(uuid) TO agent_app;
GRANT EXECUTE ON FUNCTION purge_audit(timestamptz) TO agent_app, agent_retention;
GRANT EXECUTE ON FUNCTION count_running_tasks(uuid) TO agent_app;
CREATE OR REPLACE FUNCTION task_workspace(task uuid) RETURNS uuid
LANGUAGE sql
SECURITY DEFINER
SET search_path = public AS $$
  SELECT workspace_id FROM tasks WHERE id = task;
$$;

GRANT EXECUTE ON FUNCTION claim_next_job() TO agent_app;
GRANT EXECUTE ON FUNCTION reclaim_stale_tasks(timestamptz) TO agent_app;
GRANT EXECUTE ON FUNCTION task_workspace(uuid) TO agent_app;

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

GRANT EXECUTE ON FUNCTION claim_next_monitor() TO agent_app;
GRANT EXECUTE ON FUNCTION reclaim_stale_monitors(timestamptz) TO agent_app;
GRANT EXECUTE ON FUNCTION monitor_workspace(uuid) TO agent_app;
REVOKE UPDATE, DELETE ON audit_events FROM agent_app;
