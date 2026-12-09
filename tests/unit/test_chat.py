"""Conversation turns keep history and stop write tools until the operator agrees."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from uuid import uuid4

from pydantic import BaseModel

from engineering_agent.application.chat import ChatSession, chat_prompt
from engineering_agent.domain.enums import Permission
from engineering_agent.domain.llm import LLMResult, Message, ModelRef, ToolCall, ToolSpec
from engineering_agent.llm.catalog import QWEN3_8_FLASH
from engineering_agent.tools.fixtures import fixture_tools
from engineering_agent.tools.port import WorkspaceContext


class ScriptedLLM:
    def __init__(self, results: list[LLMResult]) -> None:
        self._results = results
        self.sent: list[list[Message]] = []

    def complete(
        self,
        *,
        model: ModelRef,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec] | None,
        response_model: type[BaseModel] | None,
        timeout_s: float,
    ) -> LLMResult:
        _ = (model, tools, response_model, timeout_s)
        self.sent.append(list(messages))
        return self._results.pop(0)


def _context(directory: Path) -> WorkspaceContext:
    (directory / "fixtures").mkdir(parents=True)
    (directory / "fixtures" / "lookup.json").write_text(
        json.dumps({"status": "ok"}), encoding="utf-8"
    )
    return WorkspaceContext(workspace_id=uuid4(), data_dir=str(directory), binding={})


def test_chat_remembers_the_previous_turn(tmp_path: Path) -> None:
    script = ScriptedLLM(
        [
            LLMResult(message=Message(role="assistant", content="hello")),
            LLMResult(message=Message(role="assistant", content="still here")),
        ]
    )
    session = ChatSession(
        llm=script,
        model=QWEN3_8_FLASH,
        tools=[],
        system_prompt=chat_prompt("be brief"),
        workspace=_context(tmp_path),
        role_ceiling=Permission.read,
        workspace_ceiling=Permission.read,
        approver=lambda _name, _arguments: False,
    )
    assert session.say("hi") == "hello"
    assert session.say("again") == "still here"
    assert any(message.content == "hi" for message in script.sent[1])


def test_chat_rejects_a_write_without_approval(tmp_path: Path) -> None:
    call = ToolCall(id="1", name="fixture_write", arguments={"key": "status", "value": "ready"})
    script = ScriptedLLM(
        [
            LLMResult(message=Message(role="assistant", content=""), tool_calls=[call]),
            LLMResult(message=Message(role="assistant", content="I did not write it.")),
        ]
    )
    session = ChatSession(
        llm=script,
        model=QWEN3_8_FLASH,
        tools=fixture_tools(),
        system_prompt="engineer",
        workspace=_context(tmp_path),
        role_ceiling=Permission.write,
        workspace_ceiling=Permission.write,
        approver=lambda _name, _arguments: False,
    )
    assert session.say("update the fixture") == "I did not write it."
    stored = json.loads((tmp_path / "fixtures" / "lookup.json").read_text(encoding="utf-8"))
    assert stored["status"] == "ok"
    assert session.messages[-2].content == "the operator rejected this action"


def test_browser_chat_waits_for_approval(tmp_path: Path) -> None:
    call = ToolCall(id="1", name="fixture_write", arguments={"key": "status", "value": "ready"})
    script = ScriptedLLM(
        [
            LLMResult(message=Message(role="assistant", content="I can update it."), tool_calls=[call]),
            LLMResult(message=Message(role="assistant", content="I did not write it.")),
        ]
    )
    session = ChatSession(
        llm=script,
        model=QWEN3_8_FLASH,
        tools=fixture_tools(),
        system_prompt="engineer",
        workspace=_context(tmp_path),
        role_ceiling=Permission.write,
        workspace_ceiling=Permission.write,
        approver=lambda _name, _arguments: True,
        defer_writes=True,
    )
    turn = session.respond("update the fixture")
    assert turn.approval is not None
    assert turn.approval.tool == "fixture_write"
    stored = json.loads((tmp_path / "fixtures" / "lookup.json").read_text(encoding="utf-8"))
    assert stored["status"] == "ok"
    assert session.decide(False).text == "I did not write it."
    stored = json.loads((tmp_path / "fixtures" / "lookup.json").read_text(encoding="utf-8"))
    assert stored["status"] == "ok"


def test_chat_answers_from_evidence_when_tools_keep_going(tmp_path: Path) -> None:
    call = ToolCall(id="1", name="fixture_lookup", arguments={"key": "status"})

    class ToolLoop:
        def complete(
            self,
            *,
            model: ModelRef,
            messages: Sequence[Message],
            tools: Sequence[ToolSpec] | None,
            response_model: type[BaseModel] | None,
            timeout_s: float,
        ) -> LLMResult:
            _ = (model, messages, response_model, timeout_s)
            if not tools:
                return LLMResult(
                    message=Message(role="assistant", content="Possible issues: none. Critical: none.")
                )
            return LLMResult(message=Message(role="assistant", content=""), tool_calls=[call])

    session = ChatSession(
        llm=ToolLoop(),
        model=QWEN3_8_FLASH,
        tools=fixture_tools(),
        system_prompt="engineer",
        workspace=_context(tmp_path),
        role_ceiling=Permission.read,
        workspace_ceiling=Permission.read,
        approver=lambda _name, _arguments: False,
    )
    assert session.say("review serp") == "Possible issues: none. Critical: none."


def test_rejected_login_does_not_stop_chat_startup() -> None:
    from engineering_agent.composition import optional_integration
    from engineering_agent.core.errors import IntegrationAuthError

    def reject() -> object:
        raise IntegrationAuthError("HTTP 401")

    client, notice = optional_integration("Jira", reject)
    assert client is None
    assert notice is not None
    assert "Jira" in notice
    ready, notice = optional_integration("Jira", lambda: "ready")
    assert ready == "ready"
    assert notice is None
