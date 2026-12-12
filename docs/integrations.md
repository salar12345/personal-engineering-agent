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

`Authorization: Bearer` or HTTP basic auth, plus `X-Requested-By: engineering-agent`. Searches use `POST /api/views/search/sync`, cap the range at 24 hours unless the task binding sets `allow_wide_logs`, return at most 200 messages, and truncate each message to 2 KB after redaction. `patterns()` keeps the 20 most common messages.

## Sentry

Bearer token against `https://sentry.io` or a self-hosted base URL. Projects outside the allowlist are not requested. The client lists issues, the latest event's frames, and releases. It does not resolve, ignore, assign, or delete.

## Correlation

The DevOps profile's report is `IncidentReport`. A confirmed finding must cite ids from the same task or, for a monitoring run, from that run's findings. The runner rejects a report that cites anything else. Hypotheses may be weaker, and they still cannot cite unknown ids. Hourly monitoring uses the same report shape and skips the model when the DevOps role has no assignment.
