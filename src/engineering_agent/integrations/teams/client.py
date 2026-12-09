"""Device-code sign-in and the Teams reads this agent needs."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import httpx

from engineering_agent.core.errors import IntegrationAuthError, IntegrationError

GRAPH = "https://graph.microsoft.com/v1.0"
TOKEN_URL = "https://login.microsoftonline.com/organizations/oauth2/v2.0/token"
DEVICE_URL = "https://login.microsoftonline.com/organizations/oauth2/v2.0/devicecode"
# Microsoft Graph Command Line Tools. The user consents to the scopes at sign-in.
PUBLIC_CLIENT = "14d82eec-204b-4c2f-b7e8-296a70dab67e"
SCOPES = " ".join(
    [
        "offline_access",
        "https://graph.microsoft.com/User.Read",
        "https://graph.microsoft.com/Chat.ReadWrite",
        "https://graph.microsoft.com/ChannelMessage.Read.All",
        "https://graph.microsoft.com/ChannelMessage.Send",
    ]
)


@dataclass
class DeviceLogin:
    device_code: str = field(repr=False)
    user_code: str
    verification_uri: str
    interval: int
    expires_in: int


@dataclass
class TeamsTokens:
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    expires_at: float
    scope: str = SCOPES


class TeamsClient:
    def __init__(
        self,
        tokens: TeamsTokens,
        *,
        client: httpx.Client | None = None,
        client_id: str = PUBLIC_CLIENT,
        timeout: float = 30.0,
    ) -> None:
        self.tokens = tokens
        self._client_id = client_id
        self._timeout = timeout
        self._owns = client is None
        self._http = client or httpx.Client(timeout=httpx.Timeout(timeout))

    def close(self) -> None:
        if self._owns:
            self._http.close()

    def me(self) -> str:
        payload = self._get("/me")
        return str(payload.get("id") or "")

    def chats(self) -> list[dict[str, Any]]:
        payload = self._get("/me/chats", params={"$top": "50"})
        return _items(payload)

    def chats_with_members(self) -> list[dict[str, Any]]:
        try:
            payload = self._get("/me/chats", params={"$expand": "members", "$top": "50"})
            return _items(payload)
        except IntegrationError:
            detailed: list[dict[str, Any]] = []
            for chat in self.chats():
                chat_id = str(chat.get("id") or "")
                if not chat_id:
                    continue
                copied = dict(chat)
                copied["members"] = _items(self._get(f"/me/chats/{_seg(chat_id)}/members"))
                detailed.append(copied)
            return detailed

    def chat_messages(self, chat_id: str) -> list[dict[str, Any]]:
        payload = self._get(f"/me/chats/{_seg(chat_id)}/messages", params={"$top": "15"})
        return _items(payload)

    def send_chat(self, chat_id: str, text: str) -> None:
        self._post(
            f"/me/chats/{_seg(chat_id)}/messages",
            {"body": {"contentType": "text", "content": text}},
        )

    def joined_teams(self) -> list[dict[str, Any]]:
        return _items(self._get("/me/joinedTeams"))

    def channels(self, team_id: str) -> list[dict[str, Any]]:
        return _items(self._get(f"/teams/{_seg(team_id)}/channels"))

    def channel_messages(self, team_id: str, channel_id: str) -> list[dict[str, Any]]:
        payload = self._get(
            f"/teams/{_seg(team_id)}/channels/{_seg(channel_id)}/messages",
            params={"$top": "20"},
        )
        return _items(payload)

    def reply_channel(self, team_id: str, channel_id: str, message_id: str, text: str) -> None:
        self._post(
            f"/teams/{_seg(team_id)}/channels/{_seg(channel_id)}/messages/{_seg(message_id)}/replies",
            {"body": {"contentType": "text", "content": text}},
        )

    def _get(self, path: str, params: dict[str, str] | None = None) -> dict[str, Any]:
        return self._send("GET", path, params=params)

    def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return self._send("POST", path, json_body=body)

    def _send(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self._refresh_if_needed()
        response = self._http.request(
            method,
            GRAPH + path,
            params=params,
            json=json_body,
            headers={"Authorization": f"Bearer {self.tokens.access_token}"},
            timeout=self._timeout,
        )
        if response.status_code == 401:
            self._refresh()
            response = self._http.request(
                method,
                GRAPH + path,
                params=params,
                json=json_body,
                headers={"Authorization": f"Bearer {self.tokens.access_token}"},
                timeout=self._timeout,
            )
        if response.status_code in {401, 403}:
            raise IntegrationAuthError(f"HTTP {response.status_code}")
        if response.status_code >= 400:
            raise IntegrationError(f"HTTP {response.status_code}", status_code=response.status_code)
        if not response.content:
            return {}
        loaded = response.json()
        return loaded if isinstance(loaded, dict) else {}

    def _refresh_if_needed(self) -> None:
        if self.tokens.expires_at - time.time() < 60:
            self._refresh()

    def _refresh(self) -> None:
        self.tokens = redeem(
            self._http,
            {
                "client_id": self._client_id,
                "grant_type": "refresh_token",
                "refresh_token": self.tokens.refresh_token,
                "scope": self.tokens.scope,
            },
        )


def begin_device_login(
    client: httpx.Client, *, client_id: str = PUBLIC_CLIENT, scope: str = SCOPES
) -> DeviceLogin:
    response = client.post(DEVICE_URL, data={"client_id": client_id, "scope": scope}, timeout=30)
    if response.status_code >= 400:
        raise IntegrationAuthError(f"HTTP {response.status_code}")
    body = _object(response)
    return DeviceLogin(
        device_code=str(body["device_code"]),
        user_code=str(body["user_code"]),
        verification_uri=str(body.get("verification_uri") or "https://login.microsoft.com/device"),
        interval=int(body.get("interval") or 5),
        expires_in=int(body.get("expires_in") or 900),
    )


def poll_device_login(
    client: httpx.Client,
    login: DeviceLogin,
    *,
    client_id: str = PUBLIC_CLIENT,
    scope: str = SCOPES,
) -> TeamsTokens | None:
    response = client.post(
        TOKEN_URL,
        data={
            "client_id": client_id,
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "device_code": login.device_code,
        },
        timeout=30,
    )
    body = _object(response)
    if response.status_code == 400 and body.get("error") in {"authorization_pending", "slow_down"}:
        return None
    if response.status_code >= 400:
        raise IntegrationAuthError(str(body.get("error") or f"HTTP {response.status_code}"))
    return _tokens(body, scope)


def redeem(client: httpx.Client, form: dict[str, str]) -> TeamsTokens:
    response = client.post(TOKEN_URL, data=form, timeout=30)
    body = _object(response)
    if response.status_code >= 400:
        raise IntegrationAuthError(str(body.get("error") or f"HTTP {response.status_code}"))
    return _tokens(body, form.get("scope") or SCOPES)


def tokens_to_json(tokens: TeamsTokens) -> str:
    return json.dumps(
        {
            "access_token": tokens.access_token,
            "refresh_token": tokens.refresh_token,
            "expires_at": tokens.expires_at,
            "scope": tokens.scope,
        }
    )


def tokens_from_json(raw: str) -> TeamsTokens:
    try:
        loaded = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise IntegrationAuthError("saved Microsoft sign-in is unreadable") from exc
    if not isinstance(loaded, dict):
        raise IntegrationAuthError("saved Microsoft sign-in is unreadable")
    access = str(loaded.get("access_token") or "")
    refresh = str(loaded.get("refresh_token") or "")
    if not access or not refresh:
        raise IntegrationAuthError("saved Microsoft sign-in is unreadable")
    return TeamsTokens(
        access_token=access,
        refresh_token=refresh,
        expires_at=float(loaded.get("expires_at") or 0),
        scope=str(loaded.get("scope") or SCOPES),
    )


def _object(response: httpx.Response) -> dict[str, Any]:
    try:
        loaded = response.json()
    except json.JSONDecodeError as exc:
        raise IntegrationAuthError(f"HTTP {response.status_code}") from exc
    if not isinstance(loaded, dict):
        raise IntegrationAuthError(f"HTTP {response.status_code}")
    return loaded


def _tokens(body: dict[str, Any], scope: str) -> TeamsTokens:
    expires_in = int(body.get("expires_in") or 3600)
    refresh = str(body.get("refresh_token") or "")
    access = str(body.get("access_token") or "")
    if not access or not refresh:
        raise IntegrationAuthError("Microsoft did not return a reusable sign-in")
    return TeamsTokens(
        access_token=access,
        refresh_token=refresh,
        expires_at=time.time() + expires_in,
        scope=str(body.get("scope") or scope),
    )


def _seg(value: str) -> str:
    return quote(value, safe="")


def _items(payload: dict[str, Any]) -> list[dict[str, Any]]:
    value = payload.get("value")
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]
