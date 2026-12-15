"""A conversation with one workspace model. Write tools wait for the operator."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

from engineering_agent.core.errors import PermissionDenied
from engineering_agent.core.redaction import redact_text
from engineering_agent.domain.enums import Permission
from engineering_agent.domain.llm import LLMResult, Message, ModelRef, ToolCall
from engineering_agent.domain.policy import require_permission
from engineering_agent.llm.port import LLMPort
from engineering_agent.tools.port import Tool, WorkspaceContext
from engineering_agent.tools.teams_tools import TEAMS_SEND

Approver = Callable[[str, dict[str, object]], bool]
TOOL_ROUNDS = 10
_ANSWER_NOW = (
    "Stop calling tools. Answer the operator's latest request from the tool results already "
    "in this conversation. Give the possible issues, then the critical issues and tasks, "
    "when that is what was asked. Say what is unknown instead of guessing."
)


@dataclass
class ApprovalRequest:
    tool: str
    arguments: dict[str, object]


@dataclass
class ChatTurn:
    text: str
    approval: ApprovalRequest | None = None


@dataclass
class _Pause:
    call_id: str
    name: str
    arguments: dict[str, object]
    rest: list[ToolCall] = field(default_factory=list)


class ChatSession:
    def __init__(
        self,
        *,
        llm: LLMPort,
        model: ModelRef,
        tools: Sequence[Tool],
        system_prompt: str,
        workspace: WorkspaceContext,
        role_ceiling: Permission,
        workspace_ceiling: Permission,
        approver: Approver,
        defer_writes: bool = False,
        final_instruction: str | None = None,
        rounds: int = TOOL_ROUNDS,
    ) -> None:
        self._rounds = rounds
        self._llm = llm
        self._model = model
        self._tools = {tool.name: tool for tool in tools}
        self._workspace = workspace
        self._role_ceiling = role_ceiling
        self._workspace_ceiling = workspace_ceiling
        self._approver = approver
        self._defer_writes = defer_writes
        self._final_instruction = final_instruction or _ANSWER_NOW
        self._pause: _Pause | None = None
        self.messages: list[Message] = [Message(role="system", content=system_prompt)]

    def say(self, text: str) -> str:
        return self.respond(text).text

    def revise(self, instruction: str) -> str:
        self.messages.append(Message(role="user", content=instruction))
        result = self._complete(self.messages, with_tools=False)
        reply = result.message.content.strip()
        self.messages.append(Message(role="assistant", content=reply))
        return reply

    def respond(self, text: str) -> ChatTurn:
        if self._pause is not None:
            return self._paused_turn("Approve or reject the pending action first.")
        self.messages.append(Message(role="user", content=text))
        return self._drive(None, "")

    def decide(self, approved: bool) -> ChatTurn:
        pause = self._pause
        if pause is None:
            return ChatTurn(text="Nothing is waiting for approval.")
        self._pause = None
        if approved:
            self.messages.append(self._execute(pause.call_id, pause.name, pause.arguments))
        else:
            self.messages.append(
                self._tool_message(pause.call_id, "the operator rejected this action")
            )
        return self._drive(pause.rest, "")

    def _paused_turn(self, text: str) -> ChatTurn:
        pause = self._pause
        if pause is None:
            return ChatTurn(text=text)
        return ChatTurn(
            text=text,
            approval=ApprovalRequest(tool=pause.name, arguments=pause.arguments),
        )

    def _drive(self, pending: list[ToolCall] | None, preface: str) -> ChatTurn:
        calls = pending
        for _ in range(self._rounds):
            if calls is None:
                result = self._complete(self.messages, with_tools=True)
                if not result.tool_calls:
                    reply = result.message.content.strip()
                    self.messages.append(Message(role="assistant", content=reply))
                    return ChatTurn(text=reply)
                preface = result.message.content.strip()
                self.messages.append(
                    Message(
                        role="assistant",
                        content=result.message.content,
                        tool_calls=result.tool_calls,
                    )
                )
                calls = list(result.tool_calls)
            while calls:
                call = calls.pop(0)
                outcome = self._prepare(call.id, call.name, dict(call.arguments))
                if isinstance(outcome, _Pause):
                    outcome.rest = calls
                    self._pause = outcome
                    return self._paused_turn(preface)
                self.messages.append(outcome)
            calls = None
        return self._answer_from_evidence()

    def _answer_from_evidence(self) -> ChatTurn:
        result = self._complete(
            [*self.messages, Message(role="user", content=self._final_instruction)],
            with_tools=False,
        )
        reply = result.message.content.strip() or "The gathered evidence did not support an answer."
        self.messages.append(Message(role="assistant", content=reply))
        return ChatTurn(text=reply)

    def _complete(self, messages: Sequence[Message], *, with_tools: bool) -> LLMResult:
        return self._llm.complete(
            model=self._model,
            messages=messages,
            tools=[tool.spec for tool in self._tools.values()] if with_tools else None,
            response_model=None,
            timeout_s=120,
        )

    def _prepare(self, call_id: str, name: str, arguments: dict[str, object]) -> Message | _Pause:
        tool = self._tools.get(name)
        if tool is None:
            return self._tool_message(call_id, f"tool {name} is not available")
        try:
            require_permission(self._role_ceiling, tool.permission)
            if tool.name != TEAMS_SEND:
                require_permission(self._workspace_ceiling, tool.permission)
        except PermissionDenied as exc:
            return self._tool_message(call_id, str(exc))
        if tool.permission != Permission.read and tool.name != TEAMS_SEND:
            if self._defer_writes:
                return _Pause(call_id=call_id, name=name, arguments=arguments)
            if not self._approver(name, arguments):
                return self._tool_message(call_id, "the operator rejected this action")
        return self._execute(call_id, name, arguments)

    def _execute(self, call_id: str, name: str, arguments: dict[str, object]) -> Message:
        tool = self._tools.get(name)
        if tool is None:
            return self._tool_message(call_id, f"tool {name} is not available")
        try:
            raw = tool.execute(self._workspace, arguments)
        except Exception as exc:
            return self._tool_message(call_id, f"{type(exc).__name__}: {exc}")
        return self._tool_message(call_id, redact_text(str(raw)))

    @staticmethod
    def _tool_message(call_id: str, content: str) -> Message:
        return Message(role="tool", content=content, tool_call_id=call_id, untrusted=True)


def chat_prompt(role_prompt: str) -> str:
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return (
        role_prompt
        + " You are in a conversation with the operator. "
        + f"The current time is {now}. Use it when a tool needs a time range. "
        + "Answer in plain text. Use a tool only when it is needed to answer."
    )
