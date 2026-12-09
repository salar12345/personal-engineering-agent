"""OpenAI-compatible Chat Completions adapter. The API is stateless; history is ours."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from typing import Any

import httpx
from pydantic import BaseModel

from engineering_agent.core.errors import InvalidRequest, ProviderTimeout
from engineering_agent.domain.enums import WireProtocol
from engineering_agent.domain.llm import LLMResult, Message, ModelRef, ToolSpec
from engineering_agent.llm.http import raise_for_status
from engineering_agent.llm.parsing import (
    chat_tools,
    extract_json,
    schema_for,
    tool_call,
    usage_from,
)
from engineering_agent.llm.retry import with_retries


class OpenAIChatAdapter:
    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        client: httpx.Client | None = None,
        sleeper: Callable[[float], None] | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._client = client or httpx.Client(
            base_url=self._base_url,
            headers=headers,
            timeout=httpx.Timeout(60.0),
        )
        self._sleeper = sleeper

    def complete(
        self,
        *,
        model: ModelRef,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec] | None,
        response_model: type[BaseModel] | None,
        timeout_s: float,
    ) -> LLMResult:
        if model.wire_protocol != WireProtocol.openai_chat_completions:
            raise InvalidRequest("model is not an OpenAI-compatible chat model")

        def attempt() -> LLMResult:
            return self._once(
                model=model,
                messages=messages,
                tools=tools,
                response_model=response_model,
                timeout_s=timeout_s,
            )

        if self._sleeper is None:
            return with_retries(attempt)
        return with_retries(attempt, sleeper=self._sleeper)

    def _once(
        self,
        *,
        model: ModelRef,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec] | None,
        response_model: type[BaseModel] | None,
        timeout_s: float,
    ) -> LLMResult:
        payload: dict[str, object] = {
            "model": model.model_key,
            "messages": _chat_messages(messages),
        }
        rendered = chat_tools(tools)
        if rendered:
            payload["tools"] = rendered
        if (
            response_model is not None
            and model.capabilities.structured_output.value == "json_schema"
        ):
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": response_model.__name__,
                    "schema": schema_for(response_model),
                },
            }
        try:
            response = self._client.post("/chat/completions", json=payload, timeout=timeout_s)
        except httpx.TimeoutException as exc:
            raise ProviderTimeout("provider timed out") from exc
        raise_for_status(response)
        body = _response_body(response)
        choice = body["choices"][0]
        message = choice["message"]
        calls = []
        for raw in message.get("tool_calls") or []:
            function = raw.get("function") or {}
            calls.append(
                tool_call(
                    str(raw.get("id") or ""),
                    str(function.get("name") or ""),
                    function.get("arguments"),
                )
            )
        text = message.get("content") or ""
        parsed = None
        if response_model is not None and text:
            parsed = response_model.model_validate_json(extract_json(text)).model_dump(mode="json")
        return LLMResult(
            message=Message(role="assistant", content=text, tool_calls=calls),
            tool_calls=calls,
            parsed=parsed,
            usage=usage_from(body),
            provider_request_id=str(body.get("id")) if body.get("id") else None,
            finish_reason=str(choice.get("finish_reason") or "stop"),
        )


def _chat_messages(messages: Sequence[Message]) -> list[dict[str, Any]]:
    rendered: list[dict[str, Any]] = []
    for message in messages:
        item: dict[str, Any] = {"role": message.role, "content": message.content}
        if message.tool_call_id:
            item["tool_call_id"] = message.tool_call_id
        if message.tool_calls:
            item["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {"name": call.name, "arguments": json.dumps(call.arguments)},
                }
                for call in message.tool_calls
            ]
        rendered.append(item)
    return rendered


def _response_body(response: httpx.Response) -> dict[str, Any]:
    """Read a chat completion, including a JSON body followed by ``data: [DONE]``."""
    text = response.text.strip()
    if text.startswith("data:") or "\ndata:" in text or text.endswith("data: [DONE]"):
        parsed = _sse_payload(text)
        if parsed is not None:
            return parsed
    try:
        loaded = json.loads(text)
    except json.JSONDecodeError:
        loaded, _ = json.JSONDecoder().raw_decode(text)
    if not isinstance(loaded, dict):
        raise InvalidRequest("provider returned an unexpected body")
    return loaded


def _sse_payload(text: str) -> dict[str, Any] | None:
    payloads: list[dict[str, Any]] = []
    for line in text.splitlines() or [text]:
        piece = line.strip()
        if "data:" in piece and not piece.startswith("{"):
            piece = piece.removeprefix("data:").strip()
        elif piece.endswith("data: [DONE]"):
            piece = piece[: -len("data: [DONE]")].strip()
        if not piece or piece == "[DONE]":
            continue
        try:
            loaded = json.loads(piece)
        except json.JSONDecodeError:
            try:
                loaded, _ = json.JSONDecoder().raw_decode(piece)
            except json.JSONDecodeError:
                continue
        if isinstance(loaded, dict) and "choices" in loaded:
            payloads.append(loaded)
    if not payloads:
        return None
    return payloads[-1]
