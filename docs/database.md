# Database

Postgres is the system of record. Embeddings live only on `knowledge_chunks` (`vector(384)`). Raw tool output is not embedded.

## Tables

- `users` holds the single local operator.
- `workspaces` and `workspace_policies` are the tenant and its ceiling, retention, and server-side model flag.
- `llm_providers`, `llm_models`, and `workspace_model_assignments` select a model per role.
- `secrets` stores ciphertext, nonce, and key version. There is no plaintext column.
- `integrations` and `repository_allowances` hold non-secret settings and the repo allowlist, including an optional clone URL and extra commands.
- `agent_profiles` stores the shipped prompts.
- `tasks`, `task_steps`, `tool_executions`, `approval_requests`, and `jobs` are the execution log. `tasks.binding` freezes repository and change-request ids.
- `monitoring_schedules`, `monitoring_runs`, and `monitoring_findings` are the hourly check. `incidents`, `incident_events`, and `incident_evidence` keep one open incident per fingerprint. `monitoring_reports` and `notification_history` store the report and the local notification. Each incident also holds its follow-up task: `task_status` (`open`, `handed_off`, `dismissed`), `assignee`, `task_ref`, `task_note`, and `handed_off_at`. `incident_actions` keeps each Hand off, Investigate and Resolve run of an incident: its status (`running`, `done`, `no_change`, `failed`), a one-line summary, the full result, and any link, branch and commit.
- `knowledge_documents` and `knowledge_chunks` use a check constraint: personal scope has a null workspace id, workspace scope does not.
- `task_memories` stores a summary and an optional promoted document.
- `audit_events` is append-only for `agent_app`. Metadata is limited to status, count, tool name, error class, kind, and slug.

## Row-level security

`app_current_workspace()` returns a uuid only when the setting is a uuid. Tenant policies match `workspace_id`. Knowledge policies also allow `scope = 'personal'`. Workspace listing allows the operator setting `*`. Secrets do not.

`delete_workspace`, `purge_audit`, `count_running_tasks`, `claim_next_job`, `reclaim_stale_tasks`, `claim_next_monitor`, `reclaim_stale_monitors`, and `monitor_workspace` are security definer functions so cascade delete and the queues still work while ordinary queries stay filtered.

## Retention

Tool payloads and monitoring finding text older than the workspace policy (default 30 days) are replaced with an expired marker. Incident titles and reports stay. Audit rows stay until `purge_audit` removes rows older than 365 days. Knowledge stays until you delete it.

Enable `vector` in the base schema. New tables that carry `workspace_id` need `ENABLE` and `FORCE ROW LEVEL SECURITY` plus a policy. The checklist is in `alembic/script.py.mako` and `alembic/schema.sql`.

## Migrations

`0001` loads `alembic/schema.sql`, which is the complete current schema. A fresh database therefore already has every object when the later revisions run, while an existing database gets them from those revisions. So when you add a revision, put the change in `schema.sql` too, and write the revision so it is safe to repeat: `CREATE TABLE IF NOT EXISTS`, `CREATE INDEX IF NOT EXISTS`, `ADD COLUMN IF NOT EXISTS`, `CREATE OR REPLACE FUNCTION`, and `DROP POLICY IF EXISTS` before `CREATE POLICY`. Check it with `alembic upgrade head` on an empty database.
