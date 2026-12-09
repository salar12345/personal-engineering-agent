# Phase 2

The LLM port, the Grok 4.7 Responses adapter, and the OpenAI-compatible Chat Completions adapter are in place. A company workspace cannot be assigned the demo model that requires server-side storage.

`agent models assign` stores the catalog id on the workspace role and rejects a company assignment that needs server-side storage. `agent ping` sends one fixed prompt through the assigned model and prints token usage. The API key is the workspace `llm` secret.

Contract fixtures replay a tool call and a 429. The 429 is retried three times and then raised as `RateLimited`. No live Grok call runs in CI.
