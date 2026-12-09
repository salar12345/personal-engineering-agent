# Phase 1

Workspaces can be created, listed, selected, deactivated, and deleted. Secrets are AES-GCM ciphertext. Audit metadata cannot carry the token. Deleting a workspace removes its directory and rows and leaves the other workspace.

Integration tests cover ciphertext, cross-workspace reads, RLS, and cascade delete when Postgres is available. `tests/architecture/test_rls.py` fails if a table with `workspace_id` lacks forced row-level security or a policy.
