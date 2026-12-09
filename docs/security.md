# Security

## Threats and mitigations

- **Credential exposure.** Ciphertext at rest, redaction in logs and tool rows, secrets read from stdin, subprocess environments scrubbed. The master key is readable by your OS user. Full-disk encryption is the machine control.
- **Cross-workspace leakage.** Repository methods run inside a workspace scope, SQL repeats the scope predicate, and row-level security filters again. Personal notes are ingested only by an explicit command.
- **Prompt injection.** Tool results are untrusted messages. Permissions are checked after the model responds. Write tools wait for a person. Comment and repository ids come from the task binding.
- **Malicious repository content.** Review does not execute the repository. Later command execution is an argv allowlist with `shell=False` and no network grant from this process.
- **Dangerous git.** Force push and pushes of `main` or `master` are rejected. There is no merge tool and no deploy tool.
- **Broad tokens.** Allowlists are local. A token that can see more than the allowlist still cannot be asked to fetch those repositories.
- **Production monitoring.** Read-only calls, datasource and project allowlists, time and size caps, templated metrics queries, and an audit row per secret change. The admin permission exists so a future tool must opt into it. None do today.
- **Retention and vendor storage.** Tool payloads expire. Provider calls are stateless. Company workspaces reject models that require stored provider conversations. Prompts still leave the machine when the workspace model is Grok or another external provider.
- **Local HTTP.** Bind address `127.0.0.1` only, bearer token, no anonymous task route.
- **Logs.** Redaction covers `Authorization`, `PRIVATE-TOKEN`, `xai-` and `sk-` tokens, AWS-style access keys, JWTs, and `password=`.

## Backup and restore

1. Stop the agent so no task is running.
2. Copy `$XDG_CONFIG_HOME/engineering-agent/master.key` and `api-token` to an encrypted disk. Without the master key the database secrets cannot be decrypted.
3. Dump the database from the owner role:

```bash
docker compose exec postgres pg_dump -U agent engineering_agent > engineering-agent.sql
```

4. Restore into an empty database, then `alembic upgrade head` if the dump is older than the code.
5. Confirm a workspace list and one secret round-trip in a scratch workspace before deleting the scratch workspace.

Do not commit the dump. It contains ciphertext and company documents.
