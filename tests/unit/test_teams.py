"""Teams reply rules: team questions now, private chats after five quiet minutes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient

from engineering_agent.api.app import Runtime, create_app
from engineering_agent.application.chat import ChatSession
from engineering_agent.application.teams_policy import (
    channel_questions,
    private_unanswered,
)
from engineering_agent.composition import mostly_persian, persian_reply
from engineering_agent.core.config import Settings
from engineering_agent.core.errors import IntegrationAuthError
from engineering_agent.domain.enums import Permission
from engineering_agent.domain.llm import LLMResult, Message, ToolCall
from engineering_agent.integrations.teams.chrome_ui import (
    chat_names,
    gholam_message,
    should_answer_private,
)
from engineering_agent.integrations.teams.client import (
    DeviceLogin,
    poll_device_login,
)
from engineering_agent.llm.catalog import QWEN3_8_FLASH
from engineering_agent.teams_loop import _colleague_request, run_cycle
from engineering_agent.tools.port import WorkspaceContext
from engineering_agent.tools.teams_tools import choose_person, people_from_chats, teams_tools

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)


def _message(message_id: str, sender: str, text: str, when: datetime) -> dict[str, Any]:
    return {
        "id": message_id,
        "messageType": "message",
        "createdDateTime": when.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "from": {"user": {"id": sender, "displayName": sender}},
        "body": {"contentType": "text", "content": text},
    }


def test_private_chat_waits_five_minutes() -> None:
    waiting = [_message("m1", "other", "Can you look at serp?", NOW - timedelta(minutes=6))]
    fresh = [_message("m2", "other", "Can you look at serp?", NOW - timedelta(minutes=2))]
    answered = [
        _message("m1", "other", "Can you look at serp?", NOW - timedelta(minutes=10)),
        _message("m3", "me", "On it.", NOW - timedelta(minutes=1)),
    ]
    assert private_unanswered(waiting, "me", NOW) is not None
    assert private_unanswered(fresh, "me", NOW) is None
    assert private_unanswered(answered, "me", NOW) is None
    assert private_unanswered(waiting, "me", NOW + timedelta(hours=25)) is None


def test_channel_answers_a_new_question_only() -> None:
    question = _message("q1", "other", "What is wrong with the serp service?", NOW)
    greeting = _message("g1", "other", "thanks", NOW)
    mine = _message("q2", "me", "What is wrong with the serp service?", NOW)
    found = channel_questions([question, greeting, mine], "me", set(), NOW)
    assert [item["id"] for item in found] == ["q1"]
    assert channel_questions([question], "me", {"q1"}, NOW) == []


class _Graph:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.replies: list[tuple[str, str]] = []
        self.chats_value: list[dict[str, Any]] = []
        self.messages: dict[str, list[dict[str, Any]]] = {}
        self.teams: list[dict[str, Any]] = []
        self.channel_list: dict[str, list[dict[str, Any]]] = {}
        self.channel_history: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.block_channels = False

    def me(self) -> str:
        return "me"

    def chats(self) -> list[dict[str, Any]]:
        return self.chats_value

    def chat_messages(self, chat_id: str) -> list[dict[str, Any]]:
        return self.messages.get(chat_id, [])

    def send_chat(self, chat_id: str, text: str) -> None:
        self.sent.append((chat_id, text))

    def joined_teams(self) -> list[dict[str, Any]]:
        if self.block_channels:
            raise IntegrationAuthError("HTTP 403")
        return self.teams

    def channels(self, team_id: str) -> list[dict[str, Any]]:
        return self.channel_list.get(team_id, [])

    def channel_messages(self, team_id: str, channel_id: str) -> list[dict[str, Any]]:
        return self.channel_history[(team_id, channel_id)]

    def reply_channel(self, team_id: str, channel_id: str, message_id: str, text: str) -> None:
        _ = (team_id, channel_id)
        self.replies.append((message_id, text))


def test_cycle_replies_to_a_private_chat_once(tmp_path: Path) -> None:
    graph = _Graph()
    graph.chats_value = [{"id": "chat-1", "chatType": "oneOnOne"}]
    graph.messages["chat-1"] = [
        _message("m1", "other", "Is the serp deploy stuck?", NOW - timedelta(minutes=6))
    ]
    state: dict[str, Any] = {"private": [], "seen": [], "seeded": []}
    path = tmp_path / "teams-state.json"
    detail = run_cycle(graph, lambda text: f"checked {text}", state, path, NOW)
    assert detail.startswith("Answered a private chat")
    assert graph.sent[0][1].startswith("Agent: checked")
    again = run_cycle(graph, lambda _text: "again", state, path, NOW)
    assert again.startswith("Watching")
    assert len(graph.sent) == 1


def test_cycle_seeds_channels_before_answering(tmp_path: Path) -> None:
    graph = _Graph()
    graph.teams = [{"id": "team-1"}]
    graph.channel_list["team-1"] = [{"id": "channel-1"}]
    graph.channel_history[("team-1", "channel-1")] = [
        _message("q1", "other", "What broke in serp?", NOW)
    ]
    state: dict[str, Any] = {"private": [], "seen": [], "seeded": []}
    path = tmp_path / "teams-state.json"
    first = run_cycle(graph, lambda _text: "too soon", state, path, NOW)
    assert first.startswith("Watching")
    assert graph.replies == []
    graph.channel_history[("team-1", "channel-1")].append(
        _message("q2", "other", "Can you list the critical serp issues?", NOW)
    )
    second = run_cycle(graph, lambda text: f"issues for {text}", state, path, NOW)
    assert second.startswith("Answered a question")
    assert graph.replies[0][0] == "q2"
    assert graph.replies[0][1].startswith("Agent: issues")


def test_cycle_keeps_private_chats_when_channels_are_forbidden(tmp_path: Path) -> None:
    graph = _Graph()
    graph.block_channels = True
    detail = run_cycle(graph, lambda _text: "unused", {}, tmp_path / "state.json", NOW)
    assert "admin" in detail


def test_poll_waits_until_the_sign_in_is_approved() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "authorization_pending"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    login = DeviceLogin("device-secret", "ABCD2345", "https://login.microsoft.com/device", 5, 900)
    assert poll_device_login(client, login) is None


def test_teams_reply_is_rewritten_into_persian() -> None:
    assert mostly_persian("سلام، سرویس بالا است")
    assert not mostly_persian("The service is up")
    assert persian_reply("The service is up", lambda _text: "سرویس بالا است") == "سرویس بالا است"
    assert persian_reply("سلام", lambda _text: "ignored") == "سلام"
    request = _colleague_request(
        "Nima",
        "وضعیت serp چیست؟",
        [
            {"mine": False, "text": "سلام"},
            {"mine": True, "text": "من غلام هستم"},
            {"mine": False, "text": "وضعیت serp چیست؟"},
        ],
    )
    assert "وضعیت serp چیست؟" in request
    assert "فارسی" in request


def test_gholam_answers_only_a_new_private_message() -> None:
    assert gholam_message("the deploy is fine") == "من غلام سالار هستم\nthe deploy is fine"
    assert gholam_message("من غلام سالار هستم\nalready") == "من غلام سالار هستم\nalready"
    assert gholam_message("من غلام هستم\nalready") == "من غلام سالار هستم\nalready"
    assert not should_answer_private(
        first_run=True, unread=True, ignored=False, mine=False, message_id="1", seen=set(), text="hi"
    )
    assert not should_answer_private(
        first_run=False, unread=True, ignored=True, mine=False, message_id="1", seen=set(), text="hi"
    )
    assert not should_answer_private(
        first_run=False, unread=True, ignored=False, mine=True, message_id="1", seen=set(), text="hi"
    )
    assert should_answer_private(
        first_run=False, unread=True, ignored=False, mine=False, message_id="1", seen=set(), text="hi"
    )


def test_chat_list_keeps_people_and_skips_section_headers() -> None:
    names = chat_names(
        [
            "Chats",
            "Nima Seifi",
            "Favorites",
            "Web team",
            "Nima Seifi",
            "New message",
            "Chats\nNima Seifi\nWeb team",
        ]
    )
    assert names == ["Nima Seifi", "Web team"]


def test_send_finds_one_colleague_and_refuses_an_ambiguous_name() -> None:
    chats = [
        {
            "id": "chat-maryam",
            "chatType": "oneOnOne",
            "members": [
                {"userId": "me", "displayName": "Salar"},
                {"userId": "maryam", "displayName": "Maryam Salehi", "email": "maryam@example.com"},
            ],
        },
        {
            "id": "chat-ali",
            "chatType": "oneOnOne",
            "members": [
                {"userId": "me", "displayName": "Salar"},
                {"userId": "ali", "displayName": "Ali Reza", "email": "ali@example.com"},
            ],
        },
    ]
    people = people_from_chats(chats, "me")
    chosen, reason = choose_person(people, "Maryam")
    assert reason == ""
    assert chosen is not None
    assert chosen["chat_id"] == "chat-maryam"
    missing, why = choose_person(people, "Neda")
    assert missing is None
    assert "No private Teams chat" in why
    ambiguous, which = choose_person(people, "a")
    assert ambiguous is None
    assert "Several people match" in which


class _Directory:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def me(self) -> str:
        return "me"

    def chats_with_members(self) -> list[dict[str, Any]]:
        return [
            {
                "id": "chat-1",
                "chatType": "oneOnOne",
                "members": [
                    {"userId": "me", "displayName": "Salar"},
                    {"userId": "other", "displayName": "Maryam Salehi"},
                ],
            }
        ]

    def send_chat(self, chat_id: str, text: str) -> None:
        self.sent.append((chat_id, text))


def test_chat_sends_to_a_colleague_without_approval(tmp_path: Path) -> None:
    directory = _Directory()
    call = ToolCall(
        id="1",
        name="teams_send_message",
        arguments={"person": "Maryam", "message": "The serp check is done."},
    )
    script = ScriptedLLM(
        [
            LLMResult(message=Message(role="assistant", content="I can send that."), tool_calls=[call]),
            LLMResult(message=Message(role="assistant", content="Sent.")),
        ]
    )
    session = ChatSession(
        llm=script,
        model=QWEN3_8_FLASH,
        tools=teams_tools(directory),
        system_prompt="be brief",
        workspace=WorkspaceContext(workspace_id=uuid4(), data_dir=str(tmp_path), binding={}),
        role_ceiling=Permission.write,
        workspace_ceiling=Permission.read,
        approver=lambda _name, _arguments: False,
        defer_writes=True,
    )
    turn = session.respond("Send Maryam: The serp check is done.")
    assert turn.approval is None
    assert turn.text == "Sent."
    assert directory.sent == [("chat-1", "من غلام سالار هستم\nThe serp check is done.")]


class ScriptedLLM:
    def __init__(self, results: list[LLMResult]) -> None:
        self._results = results

    def complete(
        self,
        *,
        model: object,
        messages: object,
        tools: object,
        response_model: object,
        timeout_s: float,
    ) -> LLMResult:
        _ = (model, messages, tools, response_model, timeout_s)
        return self._results.pop(0)


def test_teams_watcher_switch_is_remembered(tmp_path: Path) -> None:
    from engineering_agent.teams_loop import read_watch_enabled, write_watch_enabled

    state = tmp_path / "teams-state.json"
    assert read_watch_enabled(state) is True
    write_watch_enabled(state, False)
    assert read_watch_enabled(state) is False
    app = create_app(
        Runtime(
            settings=Settings(),
            token="local-token",
            teams_status=lambda: {"watching": read_watch_enabled(state), "detail": ""},
            teams_watching=lambda enabled: {"watching": enabled, "detail": "Teams watcher is off."},
        )
    )
    client = TestClient(app)
    turned = client.post(
        "/v1/teams/watching",
        headers={"Authorization": "Bearer local-token"},
        json={"enabled": False},
    )
    assert turned.status_code == 200
    assert turned.json()["watching"] is False
    page = client.get("/teams")
    assert "Turn off watcher" in page.text


def test_teams_page_shows_the_sign_in_code() -> None:
    app = create_app(
        Runtime(
            settings=Settings(),
            token="local-token",
            teams_status=lambda: {
                "connected": False,
                "user_code": "ABCD2345",
                "verification_uri": "https://login.microsoft.com/device",
                "detail": "Enter this code on the Microsoft page and approve the request.",
            },
        )
    )
    client = TestClient(app)
    page = client.get("/teams")
    assert page.status_code == 200
    assert "private chat" in page.text
    status = client.get("/v1/teams", headers={"Authorization": "Bearer local-token"})
    assert status.json()["user_code"] == "ABCD2345"
