"""MCP streamable HTTP client. The bearer token stays in the secret store."""

from __future__ import annotations

import json
from typing import Any

import httpx

from engineering_agent.core.errors import IntegrationAuthError, IntegrationError
from engineering_agent.core.redaction import REDACTED, cap_text, redact_text

MAX_RESULT_CHARS = 12_000


class McpClient:
    def __init__(
        self,
        *,
        base_url: str,
        token: str,
        client: httpx.Client | None = None,
        timeout: float = 60.0,
    ) -> None:
        self._url = base_url.rstrip("/")
        self._token = token
        self._timeout = timeout
        self._next_id = 0
        self._ready = False
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        if client is None:
            self._client = httpx.Client(headers=headers, timeout=httpx.Timeout(timeout))
        else:
            client.headers.update(headers)
            self._client = client

    def list_tools(self) -> list[dict[str, Any]]:
        self._ensure()
        result = self._rpc("tools/list", {})
        tools = result.get("tools") if isinstance(result, dict) else None
        if not isinstance(tools, list):
            return []
        return [item for item in tools if isinstance(item, dict) and item.get("name")]

    def call(self, name: str, arguments: dict[str, Any]) -> str:
        self._ensure()
        result = self._rpc("tools/call", {"name": name, "arguments": arguments})
        if not isinstance(result, dict):
            return ""
        parts: list[str] = []
        content = result.get("content")
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get("text"):
                    parts.append(str(item["text"]))
        text = redact_text("\n".join(parts)).replace(self._token, REDACTED)
        return cap_text(text, MAX_RESULT_CHARS)

    def _ensure(self) -> None:
        if self._ready:
            return
        self._rpc(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "engineering-agent", "version": "0.1.0"},
            },
        )
        self._rpc("notifications/initialized", {}, notify=True)
        self._ready = True

    def _rpc(self, method: str, params: dict[str, Any], *, notify: bool = False) -> dict[str, Any]:
        body: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notify:
            self._next_id += 1
            body["id"] = self._next_id
        response = self._client.post(self._url, json=body, timeout=self._timeout)
        if response.status_code in {401, 403}:
            raise IntegrationAuthError(f"HTTP {response.status_code}")
        if response.status_code >= 400:
            raise IntegrationError(f"HTTP {response.status_code}", status_code=response.status_code)
        if notify or not response.content:
            return {}
        payload = _payload(response)
        if "error" in payload:
            raise IntegrationError("MCP request failed")
        result = payload.get("result")
        return result if isinstance(result, dict) else {}


def _payload(response: httpx.Response) -> dict[str, Any]:
    content_type = response.headers.get("content-type", "")
    if "text/event-stream" not in content_type and not response.text.lstrip().startswith("event:"):
        loaded = response.json()
        return loaded if isinstance(loaded, dict) else {}
    for line in response.text.splitlines():
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data or data == "[DONE]":
            continue
        loaded = json.loads(data)
        if isinstance(loaded, dict) and ("result" in loaded or "error" in loaded):
            return loaded
    raise IntegrationError("MCP returned an empty stream")
