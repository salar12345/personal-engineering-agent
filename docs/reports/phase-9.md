# Phase 9

`agent retain` expires tool payloads according to the workspace policy and can purge audit rows older than 365 days. Secret rotation is `agent secret rotate`, which re-encrypts a new value from stdin. Restore steps are in `docs/security.md`. Redaction tests cover each pattern in the threat model.
