# Roadmap

## Run locally

```bash
docker compose up -d
python -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/alembic upgrade head
.venv/bin/agent workspace create "Personal" --kind personal
```

Copy `config/example.toml` to `$XDG_CONFIG_HOME/engineering-agent/config.toml` if you need to override the database URL. Set secrets with `agent secret set llm` and paste the token on stdin.

`agent serve` binds to `127.0.0.1` only. `/health` is open. `/v1/whoami` requires the bearer token stored next to the master key.

## Phases

| Phase | Status | What you can do |
| --- | --- | --- |
| 0 Foundation | Done | Package, Compose Postgres, health, lint, types, CI |
| 1 Workspaces | Done | Create, list, use, deactivate, delete, encrypted secrets, RLS, audit |
| 2 Models | Done | Grok Responses adapter, OpenAI-compatible adapter, storage refusal |
| 3 Task loop | Done | Checkpoints, approvals, redaction, fixture tools |
| 4 Git read | Done | GitHub and GitLab read models, diff budget, review tool set |
| 5 Observability | Done | Grafana, Graylog, Sentry read models and incident evidence rule |
| 6 Knowledge | Done | Ingest, hybrid search, personal versus workspace scope |
| 7 Comments | Done | Comment tool bound to the task, gated by approval |
| 8 Worktrees | Done | Allowlisted commands, patches, push refusal |
| 9 Hardening | Done | Payload retention, audit purge, backup notes |
| Monitoring | Done | Hourly Grafana, Graylog, and Sentry checks, deduped incidents, local report |

The useful review workflow is: raise the workspace ceiling only when you want writes, assign a model, put the repository on the allowlist, and run a reviewer task. Publishing a comment still waits for an approval record whose summary is the exact body.

## Tests

```bash
pytest
pytest --run-integration
```

Unit tests do not call xAI, GitHub, Grafana, Graylog, or Sentry. Integration tests expect the Compose database.
