# Integrations

Every adapter takes a required base URL, checks an allowlist before HTTP, and raises `IntegrationAuthError` or `NotFound` without copying the response body into the error. Retries cover 429, 408, 502, 503, and 504. POST is refused unless the call opts in. Paths containing `/api/admin` are refused.

## GitHub and GitLab

`GitHosting` returns repositories, branches, commits, comparisons, change requests, comments, and checks. Ids are prefixed with `github:` or `gitlab:`.

GitHub sends `Authorization: Bearer` to `/repos/{owner}/{repo}`. GitLab sends `PRIVATE-TOKEN` to `{base}/api/v4`. Both clients refuse a repository that is not on `repository_allowances` and make no HTTP call in that case.

The reviewer ranks non-test files first and stops at 24,000 estimated tokens of diff. Remaining paths are reported as not reviewed. The agent does not clone a repository to review it.

`publish_review_comment` and `create_change_request` exist for later phases. The comment tool reads the repository and change-request id from the task binding and ignores ids supplied by the model. There is no merge method.

## Grafana

Read dashboards, dashboard JSON, annotations, and templated Prometheus queries through `/api/ds/query`. The template set is rate, errors, latency, CPU, memory, and request rate. The model passes a metric name, a service label, and a window. Datasource uids outside the allowlist never produce a request. Tested against the Grafana 11 HTTP API shape.

## Graylog

`Authorization: Bearer` or HTTP basic auth, plus `X-Requested-By: engineering-agent`. Searches use `POST /api/views/search/sync`, cap the range at 24 hours unless the task binding sets `allow_wide_logs`, return at most 200 messages, and truncate each message to 2 KB after redaction. `patterns()` groups messages that differ only by numbers, ids, or hex values and keeps the 20 most common groups. A search can be limited to streams, named by id or title.

## Sentry

Bearer token against `https://sentry.io` or a self-hosted base URL. Projects outside the allowlist are not requested. The client lists issues, the latest event's frames, and releases. It does not resolve, ignore, assign, or delete.

## What monitoring checks

`sentry_projects` in the monitoring schedule takes project slugs and `platform:<name>` entries. `platform:python` expands, at each run, to every allowlisted project whose Sentry platform is `python` or `python-*`. `sentry_project_cap` (at most 50) limits the total. Each project is searched for issues first seen in the last hour, regressed issues (skipped when the server rejects `is:regressed`), and unresolved issues seen in the last hour that grew.

A `services` entry with `graylog_streams` is searched in those streams only, and its findings carry that service name. A `services` entry may also list `sentry_projects`; issues from those projects are filed under the service name instead of the project slug, so one service collects its Sentry and Graylog incidents together. The `/monitor` page shows one tab per service with its open incidents and its reports (`GET /v1/monitoring/reports?service=`).

Incident descriptions and generated reports present Graylog findings in a fixed developer format (`domain/graylog_report.py`): one numbered section per distinct error pattern with severity, occurrences, component, message, additional context, status, and the sample log exactly as received, then a monitoring summary table and investigation priorities. Patterns that differ only by ids are one pattern. Status compares with the previous check and, for patterns missing from it, with the last 7 days of stored findings, so an error seen earlier is never called new. Values the log does not contain are left out, and related errors are marked confirmed only when they share a correlation id. This is presentation only: queries, thresholds, severity, and the incident lifecycle are unchanged.

Every incident carries a task that stays open until you hand it to a developer, even after the incident resolves. `POST /v1/monitoring/incidents/{id}/task` takes `status` (`open`, `handed_off`, or `dismissed`), `assignee` (required for `handed_off`), an optional `ref` such as a Jira key or link, and a `note`. That endpoint only records the task in this app; nothing is sent to Jira or Teams. The page lists open tasks under "Waiting for a developer", and each service tab counts them. When no service names streams, one search runs across all streams.

### Incident buttons

Three buttons on an incident start work, and each run is stored in `incident_actions` and listed under "Agent work" on the incident.

- **Hand off** (`POST /v1/monitoring/incidents/{id}/handoff` with `developer`, `display_name`, `note`) creates a Task in the connected Jira project, assigned to that Jira user, with the incident, its latest report and the latest investigation in the description. The picker searches `GET /v1/monitoring/developers?query=`, which lists people Jira can assign in that project. The task is then marked handed off, with the Jira link as its reference. These two Jira calls exist only behind this button; no model tool can create an issue.
- **Investigate** (`POST .../investigate`) runs in the background. The engineer's model gets the read-only Graylog, Sentry, Grafana and brain tools, plus read and search tools over a fresh shallow clone of the service's repository. It writes a report with Result, What was checked, Evidence, Likely cause, Impact and Recommended fix. A new or reopened incident moves to `investigating`.
- **Resolve** (`POST .../resolve`) needs a workspace whose ceiling allows writes (`agent workspace ceiling write`). The model gets the same tools plus `repo_edit_file`, which only replaces text inside the clone. The model cannot run git. After the model finishes, the server commits any change on `agent/incident-<id>-<title>`, pushes only that branch, and stores a link that opens a merge request. If nothing changed, the run ends as `no change` with the model's reason. Nothing is merged or deployed, and pushes of `main` or `master` are refused.

The service's repository is the allowlisted repository whose last path part matches the service name (ignoring case, `-`, `_` and a numeric suffix such as `trumpet-5-23`). When two match or none does, set `"repository": "group/name"` on that service in the monitoring schedule. Clones use `ssh_base` from the git integration's settings when present (for example `ssh://git@gitssh.example.com:2222`), so they use this machine's SSH key; otherwise they use the stored clone URL. A run that is still going when the server stops is marked failed at the next start.

```json
{"sentry_projects": ["platform:python", "payment", "trumpet-5-23"],
 "sentry_project_cap": 30,
 "services": [{"name": "payment", "graylog_streams": ["payment"], "sentry_projects": ["payment"]},
              {"name": "trumpet", "graylog_streams": ["Trumpet Console log", "Trumpet Error web"],
               "sentry_projects": ["trumpet-5-23"]}]}
```

## Correlation

The DevOps profile's report is `IncidentReport`. A confirmed finding must cite ids from the same task or, for a monitoring run, from that run's findings. The runner rejects a report that cites anything else. Hypotheses may be weaker, and they still cannot cite unknown ids. Hourly monitoring uses the same report shape and skips the model when the DevOps role has no assignment.
