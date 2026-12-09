# Technology decisions

- **Python 3.11+ and FastAPI.** The package runs on 3.11 and CI uses 3.12. FastAPI serves health and a token-checked local route. Typer is the operator interface. Go and Django were set aside: the first lacks the LLM and validation libraries this project leans on, and Django's admin is unused surface.
- **SQLAlchemy 2 and Alembic.** Schema changes are versioned. The restricted role `agent_app` is what the app uses. Migrations use the database owner.
- **Postgres 16 with pgvector.** One database holds transactions, audit, jobs, full text, and vectors. Redis, Elasticsearch, and a separate vector database are not introduced.
- **Jobs.** `claim_next_job` uses `FOR UPDATE SKIP LOCKED` inside a security-definer function so the app role can claim work across workspaces without turning row-level security off for ordinary queries.
- **HTTP.** httpx is the client for GitHub, GitLab, Grafana, Graylog, Sentry, and both LLM wire protocols. The OpenAI SDK is not required to speak those JSON protocols, and contract tests replay fixtures through httpx.
- **Settings.** pydantic-settings reads defaults, then `$XDG_CONFIG_HOME/engineering-agent/config.toml`, then `AGENT_*` environment variables. `config/example.toml` is the only committed config.
- **Logs.** structlog JSON with a redaction processor. Vendor bodies are not logged.
- **Secrets.** AES-GCM with a 32-byte master key outside the repository, mode `0600`.
- **Embeddings.** `EmbeddingPort` isolates the model. Tests and the default composition use a deterministic hash embedder so company text is not sent to an embedding API and CI does not download weights. `FastEmbedAdapter` loads `BAAI/bge-small-en-v1.5` when the `knowledge` extra is installed.
- **Packaging.** Postgres runs in Docker. The app runs on the host so it can use the host network, the key file, and local worktrees.
- **Checks.** Ruff, mypy, import-linter, and pytest. Integration tests run against pgvector when `--run-integration` is set.

## Deviations from the original notes

- Adapters use httpx rather than the OpenAI SDK. The request shapes match the Responses and Chat Completions documents, and tests can assert `store: false` and the flat tool schema.
- The task runner is synchronous. pytest-asyncio is not a dependency until a route needs it.
- `tool_executions.created_at` and `tasks.binding` exist so retention and bound repository ids have a place to live.
- Git `clone` and `fetch` are on the internal allowlist because a worktree cannot be prepared without them. The model does not supply the URL.
- Import-linter ignores the composition root's imports of vendor adapters. The CLI and API still cannot import those modules themselves. Composition is the only wiring point.
- `task_workspace(uuid)` is a security-definer function added in migration `0002_task_workspace` so the worker can resolve a claimed task's workspace.
