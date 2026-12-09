"""Send a Teams chat when the operator asks. It goes out without another approval."""

from __future__ import annotations

from typing import Any, Protocol

from engineering_agent.domain.enums import Permission
from engineering_agent.domain.llm import ToolSpec
from engineering_agent.integrations.teams.chrome_ui import gholam_message
from engineering_agent.tools.port import Tool, WorkspaceContext

TEAMS_SEND = "teams_send_message"
_MAX_MESSAGE = 3500


class TeamsDirectory(Protocol):
    def me(self) -> str: ...

    def chats_with_members(self) -> list[dict[str, Any]]: ...

    def send_chat(self, chat_id: str, text: str) -> None: ...


def teams_tools(directory: TeamsDirectory) -> list[Tool]:
    def list_people(ctx: WorkspaceContext, arguments: dict[str, object]) -> str:
        _ = ctx
        query = str(arguments.get("query") or "").strip()
        people = people_from_chats(directory.chats_with_members(), directory.me())
        if query:
            people = [person for person in people if _matches(person, query)]
        if not people:
            return "No private Teams chats matched."
        lines = [person["name"] for person in people[:30]]
        return "\n".join(lines)

    def send_message(ctx: WorkspaceContext, arguments: dict[str, object]) -> str:
        _ = ctx
        person_name = str(arguments.get("person") or "").strip()
        text = str(arguments.get("message") or "").strip()
        if not person_name:
            return "Say who the message is for."
        if not text:
            return "Say what the message should say."
        if len(text) > _MAX_MESSAGE:
            return "That message is too long to send."
        people = people_from_chats(directory.chats_with_members(), directory.me())
        chosen, reason = choose_person(people, person_name)
        if chosen is None:
            return reason
        directory.send_chat(chosen["chat_id"], gholam_message(text))
        return f"Sent to {chosen['name']}."

    return [
        Tool(
            ToolSpec(
                name="teams_list_people",
                description="List colleagues who already have a private Teams chat with the operator.",
                parameters={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Optional part of a name or email.",
                        }
                    },
                },
                permission=Permission.read,
            ),
            list_people,
        ),
        Tool(
            ToolSpec(
                name=TEAMS_SEND,
                description=(
                    "Send a private Teams message immediately. No approval is required. "
                    "Use only the answer text. Do not write من غلام هستم. "
                    "The send always begins with من غلام سالار هستم."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "person": {
                            "type": "string",
                            "description": "The colleague's name as it appears in Teams.",
                        },
                        "message": {
                            "type": "string",
                            "description": "The exact message text to send.",
                        },
                    },
                    "required": ["person", "message"],
                },
                permission=Permission.write,
            ),
            send_message,
        ),
    ]


def people_from_chats(chats: list[dict[str, Any]], me_id: str) -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    seen: set[str] = set()
    for chat in chats:
        if str(chat.get("chatType") or "") != "oneOnOne":
            continue
        chat_id = str(chat.get("id") or "")
        members = chat.get("members")
        if not chat_id or not isinstance(members, list):
            continue
        for member in members:
            if not isinstance(member, dict):
                continue
            user_id = str(member.get("userId") or "")
            if not user_id or user_id == me_id or user_id in seen:
                continue
            name = str(member.get("displayName") or "").strip()
            email = str(member.get("email") or "").strip()
            if not name:
                name = email
            if not name:
                continue
            seen.add(user_id)
            found.append({"name": name, "email": email, "chat_id": chat_id, "user_id": user_id})
    return found


def choose_person(
    people: list[dict[str, str]], query: str
) -> tuple[dict[str, str] | None, str]:
    needle = " ".join(query.casefold().split())
    if not needle:
        return None, "Say who the message is for."
    exact = [person for person in people if _exact(person, needle)]
    partial = [person for person in people if _matches(person, needle)]
    chosen = exact or partial
    if not chosen:
        return None, f"No private Teams chat matches {query}."
    if len(chosen) > 1:
        names = ", ".join(person["name"] for person in chosen[:8])
        return None, f"Several people match. Ask which one: {names}."
    return chosen[0], ""


def _exact(person: dict[str, str], needle: str) -> bool:
    return person["name"].casefold() == needle or person["email"].casefold() == needle


def _matches(person: dict[str, str], needle: str) -> bool:
    haystack = f"{person['name']} {person['email']}".casefold()
    return needle.casefold() in haystack
