# Execution

Tasks move through `queued`, `planning`, `running`, `awaiting_approval`, `blocked`, `completed`, `failed`, and `cancelled`. A failed task stays failed until you start it again. Provider retries happen inside the adapter. The runner replans once after a tool error, then fails the task.

## Loop

1. Refuse an inactive workspace or a company model that requires server-side conversation storage.
2. Leave the task queued when another task is already running.
3. Ask the model for a `Plan`. Discard a plan that names a tool the runner was not given.
4. For each step, enforce the workspace ceiling and the role ceiling. Write tools create an approval that expires after 60 minutes and stop the task. The model cannot approve itself.
5. Skip a step whose tool execution already succeeded.
6. Redact and cap the tool result, persist it, and log only the redacted text.
7. Ask for the role's report. Reviewer tasks use `ReviewReport`. DevOps tasks use `IncidentReport`. Extra tool calls returned with the report are appended as steps and pass through the same gate.

Checkpoints store `plan_version`, `next_step_index`, and `loop_count`. Resume continues at that index. Limits are 12 model turns and 8 tool calls.

Context building appends personal and workspace knowledge when a retriever is configured, then the user request, then untrusted tool results. On context overflow the oldest half of the tool results is dropped once.

## Approvals

The approval summary for a review comment is the comment body. The runner refuses to publish a body that differs from the approved text. Pending approvals are a separate command from the model turn.

## Local commands

`CommandRunner` accepts an argv list, sets `shell=False`, and scrubs the environment down to `PATH`, `HOME`, locale, and a fixed git identity. Git subcommands are `status`, `diff`, `checkout`, `add`, `commit`, `push`, `clone`, `fetch`, and `rev-parse`. Force push and a push of `main` or `master` are refused. The current branch is also checked before push. Worktree paths must stay under the workspace worktree root.

No admin tool is registered. Nothing in the tool set merges or deploys.

## Monitoring

`agent serve` checks schedules once a minute. A workspace runs when `next_due_at` is due. The default interval is one hour, in the schedule timezone. One row per `(workspace, slot)` prevents a second run for the same slot. A locked run older than 15 minutes is queued again. A failed run is retried up to three times. `agent monitor run` and `POST /v1/monitoring/run` start a manual run. The local page is `/monitor`.

Grafana uses the schedule's service and metric list and the existing PromQL templates. A missing series is not an incident. Graylog compares pattern counts with the previous run. Sentry skips an issue whose count and last seen time did not change. One integration failing is stored on the run and does not cancel the others.

Findings that share a service or the same signature are one incident. The same fingerprint updates that incident. It resolves after a quiet interval and reopens if it returns within 24 hours. A notification is recorded for a new incident, a severity increase, a reopen, and a resolve, when the severity meets the workspace threshold. An unchanged incident does not notify again.
