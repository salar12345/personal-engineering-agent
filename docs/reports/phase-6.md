# Phase 6

Documents can be ingested from a local file into personal scope or the active workspace. Search mixes full text and vectors with reciprocal rank fusion. A company document is invisible from another workspace. A personal document is visible from both. Deleting a workspace removes its documents. Promotion stores the summary text, not raw tool output, via `KnowledgeService.promote_summary`.

The default embedder is local and deterministic. Install the `knowledge` extra to use FastEmbed's `BAAI/bge-small-en-v1.5` without changing retrieval.
