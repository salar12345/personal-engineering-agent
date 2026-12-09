# Phase 0

Shipped the package layout, Compose Postgres, Alembic, `/health`, structlog, Ruff, mypy, pytest, import-linter, and CI. The app rejects any bind host other than `127.0.0.1`.

Verified with `pytest` unit tests for settings and health. The pgvector image is referenced as `pgvector/pgvector:pg16`. Pin a digest after the first successful pull in an environment where the registry is reachable.
