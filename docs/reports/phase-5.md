# Phase 5

Grafana, Graylog, and Sentry read adapters honor allowlists, caps, and redaction. Confirmed incident findings without evidence ids are rejected, including ids from another task. The worker can claim a job with `SKIP LOCKED` through `claim_next_job`.

`agent worker` reclaims stale locks, claims one job at a time, and marks the job done or failed. `task_workspace` is security-definer so the worker can learn the workspace id without a superuser session.

Grafana queries are templated. The tested API shapes are Grafana 11, Graylog 5/6 absolute search, and Sentry's project issue API. The Grafana client reads `settings.datasources`, and Sentry reads `settings.organization` and `settings.projects`, from the integration row.
