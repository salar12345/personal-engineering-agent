"""LLM value objects. Adapters translate these; the orchestrator does not see wire JSON."""

from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field

from engineering_agent.domain.enums import (
    Permission,
    StructuredOutput,
    ToolCalling,
    WireProtocol,
)


class CapabilityProfile(BaseModel):
    tool_calling: ToolCalling
    structured_output: StructuredOutput
    vision: bool
    reasoning: bool
    parallel_tool_calls: bool
    requires_server_state: bool
    context_window: int
    max_output_tokens: int


class ModelRef(BaseModel):
    id: UUID | None = None
    provider: str
    model_key: str
    wire_protocol: WireProtocol
    base_url: str
    capabilities: CapabilityProfile
    allow_server_side_storage: bool = False


class Usage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0


class ToolCall(BaseModel):
    id: str
    name: str
    arguments: dict[str, object] = Field(default_factory=dict)


class Message(BaseModel):
    role: Literal["system", "user", "assistant", "tool"]
    content: str
    tool_call_id: str | None = None
    untrusted: bool = False
    tool_calls: list[ToolCall] = Field(default_factory=list)


class ToolSpec(BaseModel):
    name: str
    description: str
    parameters: dict[str, Any] = Field(default_factory=dict)
    permission: Permission


class LLMResult(BaseModel):
    message: Message
    tool_calls: list[ToolCall] = Field(default_factory=list)
    parsed: dict[str, object] | None = None
    usage: Usage = Field(default_factory=Usage)
    provider_request_id: str | None = None
    finish_reason: str = "stop"
