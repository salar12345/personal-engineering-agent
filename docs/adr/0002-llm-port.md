# ADR 0002: A small LLM port, not an agent framework

The orchestrator calls `LLMPort`. Role profiles select the model. Grok 4.7 is the first Responses adapter. Chat Completions covers OpenAI-compatible servers.

The OpenAI Agents SDK couples sessions and tool traces to one vendor. LangGraph would move checkpoints into a framework store before the loop has proven too small. LiteLLM hides the tool-schema and error differences this port is required to expose. Those options stay out of the kernel.

httpx implements the documented JSON. Tests assert the wire shape, including `store: false` and the flat Responses tool object.
