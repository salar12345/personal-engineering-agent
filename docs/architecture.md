# Architecture

The engineering agent is a modular monolith that runs on your computer and listens only on `127.0.0.1`. You are the only operator. Company Git and monitoring systems are reached through the network this machine already has.

The core does not embed a company, a Git host, or a model vendor. A workspace carries credentials, allowlists, model choice, and knowledge. Personal engineering notes are a separate scope that any active workspace may read. Company knowledge never moves the other way.

## Components

- `cli.py` and `api/app.py` parse input and check the local bearer token. They do not decide permissions.
- `application` opens transactions, stores secrets, and ingests documents.
- `orchestration/runner.py` plans, calls tools, checkpoints, and writes the report. It depends on `LLMPort` and `Tool`.
- `llm/xai_responses.py` and `llm/openai_chat.py` speak one wire protocol each. Requests set `store` to false on the Responses API and resend our own transcript.
- `integrations` returns normalized records. Allowlists are checked before HTTP.
- `persistence` is the only SQL. Row-level security is a second filter behind the workspace argument.

```mermaid
flowchart TD
  cli[CLI]
  api[LocalAPI]
  services[ApplicationServices]
  orch[Orchestrator]
  llmPort[LLMPort]
  tools[ToolRegistry]
  repos[Repositories]
  pg[(Postgres_and_pgvector)]
  adapters[Provider_and_integration_adapters]
  cli --> services
  api --> services
  services --> orch
  services --> repos
  orch --> llmPort
  orch --> tools
  llmPort --> adapters
  tools --> adapters
  repos --> pg
```

## Roles

Engineer, lead, reviewer, and DevOps are role profiles: a prompt, a tool allowlist, a model assignment, and a permission ceiling. They are not separate processes. A handoff carries a question and evidence ids. It does not carry raw tool payloads.

`agent serve` also ticks monitoring. Each active workspace has one schedule. A due slot becomes one `monitoring_runs` row. `claim_next_monitor` takes that row with `SKIP LOCKED`. Grafana, Graylog, and Sentry are collected independently. Deterministic rules open or update an incident. The DevOps model writes a report only when an incident opens, reopens, or gets more severe, and only when that role has a model assigned.

## Isolation

Every company row is tied to `workspace_id`. Postgres policies compare that column with the transaction setting `app.workspace_id`. Operator mode (`*`) can list workspaces and cannot read secrets. Deleting a workspace calls `delete_workspace`, removes the data directory, and leaves an audit tombstone without contents.

## LLM port

`LLMPort.complete` accepts messages, tool specs, and an optional Pydantic model. Adapters translate tool schemas. Grok 4.7 uses the Responses API. OpenAI-compatible servers, including a future local server, use Chat Completions. A model with `requires_server_state` cannot be used for a company workspace unless that workspace explicitly allows server-side retention.

See `docs/adr/` for the decisions behind the monolith, the port, Postgres, and stateless provider calls.
