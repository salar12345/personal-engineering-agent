"""xAI Responses API adapter. Requests are stateless and set store to false."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence

import httpx
from pydantic import BaseModel

from engineering_agent.core.errors import InvalidRequest, ProviderStorageForbidden, ProviderTimeout
from engineering_agent.domain.enums import WireProtocol
from engineering_agent.domain.llm import LLMResult, Message, ModelRef, ToolSpec
from engineering_agent.llm.http import raise_for_status
from engineering_agent.llm.parsing import (
    extract_json,
    messages_as_dicts,
    response_tools,
    schema_for,
    tool_call,
    usage_from,
)
from engineering_agent.llm.retry import with_retries


class XAIResponsesAdapter:
    """Speaks POST /v1/responses. Provider-side storage stays off."""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = "https://api.x.ai/v1",
        client: httpx.Client | None = None,
        sleeper: Callable[[float], None] | None = None,
    ) -> None:
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._client = client or httpx.Client(
            base_url=self._base_url,
            headers={"Authorization": f"Bearer {api_key}"},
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
        if model.wire_protocol != WireProtocol.xai_responses:
            raise InvalidRequest("model is not an xAI Responses model")
        if model.capabilities.requires_server_state and not model.allow_server_side_storage:
            raise ProviderStorageForbidden("refusing server-side conversation storage")
        if tools and model.capabilities.tool_calling.value == "none" and response_model is None:
            raise InvalidRequest("model cannot call tools")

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
            "input": messages_as_dicts(messages),
            "store": False,
        }
        rendered_tools = response_tools(tools)
        if rendered_tools:
            payload["tools"] = rendered_tools
        if (
            response_model is not None
            and model.capabilities.structured_output.value == "json_schema"
        ):
            payload["text"] = {
                "format": {
                    "type": "json_schema",
                    "name": response_model.__name__,
                    "schema": schema_for(response_model),
                    "strict": False,
                }
            }
        try:
            response = self._client.post("/responses", json=payload, timeout=timeout_s)
        except httpx.TimeoutException as exc:
            raise ProviderTimeout("provider timed out") from exc
        raise_for_status(response)
        body = response.json()
        return self._parse(body, response_model)

    def _parse(self, body: dict[str, object], response_model: type[BaseModel] | None) -> LLMResult:
        output = body.get("output")
        texts: list[str] = []
        calls = []
        if isinstance(output, list):
            for item in output:
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "function_call":
                    calls.append(
                        tool_call(
                            str(item.get("call_id") or item.get("id") or ""),
                            str(item.get("name") or ""),
                            item.get("arguments"),
                        )
                    )
                if item.get("type") == "message":
                    content = item.get("content")
                    if isinstance(content, list):
                        for part in content:
                            if isinstance(part, dict) and part.get("text"):
                                texts.append(str(part["text"]))
                    elif isinstance(content, str):
                        texts.append(content)
        text = "\n".join(texts).strip()
        parsed: dict[str, object] | None = None
        if response_model is not None and text:
            parsed_model = response_model.model_validate_json(extract_json(text))
            parsed = parsed_model.model_dump(mode="json")
        message = Message(
            role="assistant",
            content=text,
            tool_calls=calls,
        )
        request_id = body.get("id")
        return LLMResult(
            message=message,
            tool_calls=calls,
            parsed=parsed,
            usage=usage_from(body),
            provider_request_id=str(request_id) if request_id else None,
            finish_reason=str(body.get("status") or "completed"),
        )


def dump_payload_for_tests(payload: dict[str, object]) -> str:
    return json.dumps(payload)
