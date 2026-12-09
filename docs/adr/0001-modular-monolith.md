# ADR 0001: Modular monolith on localhost

The agent is one Python process on the host and one Postgres database in Docker. It binds to `127.0.0.1` and assumes a single operator. Company systems are reached with the host network.

A split into services would add credentials, deploys, and failure modes before there is a second operator. The host process can see the master key, the VPN, and later git worktrees. The database is the piece that benefits from a container.

Import-linter keeps domain code away from FastAPI, SQLAlchemy, and vendor clients. `composition.py` is the wiring point.
