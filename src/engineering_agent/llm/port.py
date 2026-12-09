"""Provider-neutral completion port."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from pydantic import BaseModel

from engineering_agent.domain.llm import LLMResult, Message, ModelRef, ToolSpec


class LLMPort(Protocol):
    def complete(
        self,
        *,
        model: ModelRef,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec] | None,
        response_model: type[BaseModel] | None,
        timeout_s: float,
    ) -> LLMResult:
        """Return a completion. Adapters disable provider-side conversation storage."""
