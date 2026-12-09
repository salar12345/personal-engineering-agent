# ADR 0003: Postgres for relational data, queue, and vectors

SQLite does not give us row-level security. A separate vector database and Redis add services a single operator does not need yet. Postgres 16 with pgvector stores tasks, secrets, audit, `SKIP LOCKED` jobs, full text, and 384-dimension embeddings.

Security-definer functions cover delete, audit purge, and queue claims so the restricted role does not receive a bypass-RLS privilege.
