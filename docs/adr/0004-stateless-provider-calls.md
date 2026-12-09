# ADR 0004: Stateless provider calls

xAI can store Responses for about 30 days. This agent resends its own transcript and sends `store: false`. Models flagged `requires_server_state` are refused for company workspaces unless `allow_server_side_llm_storage` is set.

Conversation state in our database is filtered by workspace. Conversation state on a vendor is not.
