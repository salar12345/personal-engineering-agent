"""Seed catalog for models. Context windows are conservative until a live model list is verified."""

from __future__ import annotations

from uuid import UUID, uuid5

from engineering_agent.domain.enums import StructuredOutput, ToolCalling, WireProtocol
from engineering_agent.domain.llm import CapabilityProfile, ModelRef

NAMESPACE = UUID("6f0b9c4e-1a2d-4c5b-9e11-0d4a6b8c2f70")


def _model(
    *,
    provider: str,
    model_key: str,
    wire: WireProtocol,
    base_url: str,
    server_state: bool,
    context_window: int = 128_000,
    max_output_tokens: int = 8192,
    vision: bool = True,
) -> ModelRef:
    return ModelRef(
        id=uuid5(NAMESPACE, f"{provider}:{model_key}"),
        provider=provider,
        model_key=model_key,
        wire_protocol=wire,
        base_url=base_url,
        capabilities=CapabilityProfile(
            tool_calling=ToolCalling.native,
            structured_output=StructuredOutput.json_schema,
            vision=vision,
            reasoning=provider == "xai",
            parallel_tool_calls=True,
            requires_server_state=server_state,
            context_window=context_window,
            max_output_tokens=max_output_tokens,
        ),
    )


GROK_4_7 = _model(
    provider="xai",
    model_key="grok-4.7",
    wire=WireProtocol.xai_responses,
    base_url="https://api.x.ai/v1",
    server_state=False,
)
OPENAI_COMPATIBLE = _model(
    provider="openai_compatible",
    model_key="local-compatible",
    wire=WireProtocol.openai_chat_completions,
    base_url="http://127.0.0.1:11434/v1",
    server_state=False,
    context_window=32_000,
)
SERVER_STATE_DEMO = _model(
    provider="xai",
    model_key="server-state-demo",
    wire=WireProtocol.xai_responses,
    base_url="https://api.x.ai/v1",
    server_state=True,
)
QWEN3_8_FLASH = _model(
    provider="openai_compatible",
    model_key="ocg/qwen3.8-flash",
    wire=WireProtocol.openai_chat_completions,
    base_url="http://104.253.134.25:20128/v1",
    server_state=False,
    context_window=262_144,
    max_output_tokens=64_000,
    vision=False,
)
DEEPSEEK_V4_PRO = _model(
    provider="openai_compatible",
    model_key="ocg/deepseek-v4-pro",
    wire=WireProtocol.openai_chat_completions,
    base_url="http://104.253.134.25:20128/v1",
    server_state=False,
    context_window=1_000_000,
    max_output_tokens=384_000,
    vision=False,
)

CATALOG: tuple[ModelRef, ...] = (
    GROK_4_7,
    OPENAI_COMPATIBLE,
    SERVER_STATE_DEMO,
    QWEN3_8_FLASH,
    DEEPSEEK_V4_PRO,
)


def model_by_key(provider: str, model_key: str) -> ModelRef | None:
    for model in CATALOG:
        if model.provider == provider and model.model_key == model_key:
            return model
    return None
