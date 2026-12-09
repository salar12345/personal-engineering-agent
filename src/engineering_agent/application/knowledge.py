"""Chunking, fusion, and the embedding port. Company text is not sent to an embedding vendor."""

from __future__ import annotations

import hashlib
from typing import Protocol


class EmbeddingPort(Protocol):
    model_name: str
    dimensions: int

    def embed(self, texts: list[str]) -> list[list[float]]: ...


class HashEmbedder:
    """Deterministic stand-in for unit tests. Production uses FastEmbedAdapter."""

    def __init__(self, dimensions: int = 384) -> None:
        self.model_name = "hash-384"
        self.dimensions = dimensions

    def embed(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for text in texts:
            digest = hashlib.sha256(text.encode("utf-8")).digest()
            values: list[float] = []
            while len(values) < self.dimensions:
                digest = hashlib.sha256(digest).digest()
                values.extend((byte / 255.0) for byte in digest)
            vectors.append(values[: self.dimensions])
        return vectors


class FastEmbedAdapter:
    """Local BAAI/bge-small-en-v1.5. Requires the knowledge extra."""

    def __init__(self, model_name: str = "BAAI/bge-small-en-v1.5") -> None:
        from fastembed import TextEmbedding  # type: ignore[import-not-found]

        self.model_name = model_name
        self._model = TextEmbedding(model_name=model_name)
        self.dimensions = 384

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [list(map(float, vector)) for vector in self._model.embed(texts)]


def chunk_text(text: str, size: int = 800, overlap: int = 100) -> list[str]:
    if not text:
        return []
    if len(text) <= size:
        return [text]
    chunks: list[str] = []
    start = 0
    while start < len(text):
        end = min(len(text), start + size)
        chunks.append(text[start:end])
        if end == len(text):
            break
        start = end - overlap
    return chunks


def reciprocal_rank_fusion(rankings: list[list[str]], k: int = 60) -> list[str]:
    scores: dict[str, float] = {}
    for ranking in rankings:
        for index, item in enumerate(ranking, start=1):
            scores[item] = scores.get(item, 0.0) + 1.0 / (k + index)
    return sorted(scores, key=lambda item: scores[item], reverse=True)


def visible_to_workspace(*, scope: str, workspace_id: str | None, active_workspace_id: str) -> bool:
    if scope == "personal":
        return workspace_id is None
    return scope == "workspace" and workspace_id == active_workspace_id
