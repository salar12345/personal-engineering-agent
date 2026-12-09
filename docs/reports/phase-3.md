# Phase 3

The runner plans, executes, checkpoints, and stops write tools for approval. Fixture lookup is confined to the workspace directory. A tool result that tells the model to write, and that contains an access-key shape, is stored and logged only in redacted form. Resume does not call a tool whose execution already succeeded. An inactive workspace cannot start.

The orchestrator profile stays read-only. `fixture_write` is on the engineer profile and still requires approval plus a workspace ceiling of `write`.

`agent task run`, `agent task resume`, and `agent approval decide` use that runner. A pending approval is printed with its id, tool name, and summary.
