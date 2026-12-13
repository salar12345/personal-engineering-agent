"""Graylog search adapter.

Username and password use HTTP basic authentication. API tokens use Bearer.
Graylog also requires the X-Requested-By header. Reader accounts cannot call the
legacy absolute-search URL, so searches use the views search the UI uses.
Messages are capped at 200 and 2 KB.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from engineering_agent.core.errors import PolicyError
from engineering_agent.core.redaction import cap_text, redact_text
from engineering_agent.domain.observability import LogEvent, LogPattern, log_pattern_key
from engineering_agent.integrations.http import send

MAX_MESSAGES = 200
MAX_MESSAGE_CHARS = 2048
MAX_RANGE = timedelta(hours=24)


class GraylogClient:
    def __init__(
        self,
        *,
        token: str = "",
        username: str = "",
        password: str = "",
        base_url: str,
        service_field: str = "service",
        correlation_fields: tuple[str, ...] = ("request_id", "correlation_id"),
        client: httpx.Client | None = None,
        timeout: float = 30.0,
    ) -> None:
        self._service_field = service_field
        self._correlation_fields = correlation_fields
        self._timeout = timeout
        self._stream_ids: dict[str, str] | None = None
        headers = {"X-Requested-By": "engineering-agent", "Accept": "application/json"}
        auth = None
        if username and password:
            auth = httpx.BasicAuth(username, password)
        elif token:
            headers["Authorization"] = f"Bearer {token}"
        if client is None:
            self._client = httpx.Client(
                base_url=base_url.rstrip("/"),
                headers=headers,
                auth=auth,
                timeout=httpx.Timeout(timeout),
            )
        else:
            client.headers.update(headers)
            if auth is not None:
                client.auth = auth
            self._client = client

    def version(self) -> str:
        payload = send(self._client, "GET", "/api/system", timeout=self._timeout).json()
        return str(payload.get("version") or "")

    def search(
        self,
        *,
        query: str,
        start: datetime,
        end: datetime,
        service: str | None = None,
        allow_wide: bool = False,
        streams: tuple[str, ...] = (),
    ) -> list[LogEvent]:
        self._check_range(start, end, allow_wide)
        full_query = query or "*"
        if service:
            full_query = f"{full_query} AND {self._service_field}:{service}"
        scoped: dict[str, Any] = {}
        if streams:
            ids = self.stream_ids(streams)
            scoped["filter"] = {
                "type": "or",
                "filters": [{"type": "stream", "id": stream_id} for stream_id in ids],
            }
        payload = send(
            self._client,
            "POST",
            "/api/views/search/sync",
            json={
                "queries": [
                    {
                        "id": "query",
                        "query": {"type": "elasticsearch", "query_string": full_query},
                        **scoped,
                        "timerange": {
                            "type": "absolute",
                            "from": _stamp(_as_utc(start)),
                            "to": _stamp(_as_utc(end)),
                        },
                        "search_types": [
                            {
                                "id": "messages",
                                "type": "messages",
                                "limit": MAX_MESSAGES,
                                "offset": 0,
                            }
                        ],
                    }
                ]
            },
            params={"timeout": "30000"},
            timeout=self._timeout,
            allow_post=True,
        ).json()
        messages = _view_messages(payload)
        events: list[LogEvent] = []
        for item in messages[:MAX_MESSAGES]:
            if not isinstance(item, dict):
                continue
            message = item.get("message") or item
            if not isinstance(message, dict):
                continue
            correlation = {
                field: str(message.get(field))
                for field in self._correlation_fields
                if message.get(field)
            }
            events.append(
                LogEvent(
                    source=str(message.get("source") or ""),
                    level=str(message.get("level") or ""),
                    message=cap_text(
                        redact_text(str(message.get("message") or "")), MAX_MESSAGE_CHARS
                    ),
                    correlation=correlation,
                )
            )
        return events

    def patterns(
        self,
        *,
        query: str,
        start: datetime,
        end: datetime,
        allow_wide: bool = False,
        streams: tuple[str, ...] = (),
    ) -> list[LogPattern]:
        events = self.search(
            query=query, start=start, end=end, allow_wide=allow_wide, streams=streams
        )
        counts: Counter[str] = Counter()
        sample: dict[str, str] = {}
        for event in events:
            key = log_pattern_key(event.message)
            counts[key] += 1
            sample.setdefault(key, event.message)
        return [
            LogPattern(message=sample[key], count=count) for key, count in counts.most_common(20)
        ]

    def stream_ids(self, streams: tuple[str, ...]) -> list[str]:
        """Accept stream ids or titles (case ignored). An unknown name is refused."""
        if self._stream_ids is None:
            payload = send(self._client, "GET", "/api/streams", timeout=self._timeout).json()
            found: dict[str, str] = {}
            for item in payload.get("streams") or []:
                if isinstance(item, dict) and item.get("id"):
                    stream_id = str(item["id"])
                    found[stream_id] = stream_id
                    found[str(item.get("title") or "").strip().casefold()] = stream_id
            self._stream_ids = found
        ids: list[str] = []
        for name in streams:
            found_id = self._stream_ids.get(name) or self._stream_ids.get(name.strip().casefold())
            if found_id is None:
                raise PolicyError(f"Graylog stream {name!r} was not found")
            if found_id not in ids:
                ids.append(found_id)
        return ids

    @staticmethod
    def _check_range(start: datetime, end: datetime, allow_wide: bool) -> None:
        if end < start:
            raise PolicyError("log time range is reversed")
        if not allow_wide and end - start > MAX_RANGE:
            raise PolicyError("log time range exceeds 24 hours")


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _stamp(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _view_messages(payload: dict[str, Any]) -> list[Any]:
    found: list[Any] = []
    results = payload.get("results")
    if isinstance(results, dict):
        for result in results.values():
            if not isinstance(result, dict):
                continue
            types = result.get("search_types")
            if not isinstance(types, dict):
                continue
            for item in types.values():
                if isinstance(item, dict):
                    messages = item.get("messages")
                    if isinstance(messages, list):
                        found.extend(messages)
        return found
    legacy = payload.get("messages")
    return legacy if isinstance(legacy, list) else found
