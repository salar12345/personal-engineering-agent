"""A conversation with one workspace model. Write tools wait for the operator."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import UTC, datetime

from engineering_agent.core.errors import PermissionDenied
from engineering_agent.core.redaction import redact_text
from engineering_agent.domain.enums import Permission
from engineering_agent.domain.llm import Message, ModelRef
from engineering_agent.domain.policy import require_permission
from engineering_agent.llm.port import LLMPort
from engineering_agent.tools.port import Tool, WorkspaceContext

Approver = Callable[[str, dict[str, object]], bool]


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
    ) -> None:
        self._llm = llm
        self._model = model
        self._tools = {tool.name: tool for tool in tools}
        self._workspace = workspace
        self._role_ceiling = role_ceiling
        self._workspace_ceiling = workspace_ceiling
        self._approver = approver
        self.messages: list[Message] = [Message(role="system", content=system_prompt)]

    def say(self, text: str) -> str:
        self.messages.append(Message(role="user", content=text))
        for _ in range(6):
            result = self._llm.complete(
                model=self._model,
                messages=self.messages,
                tools=[tool.spec for tool in self._tools.values()],
                response_model=None,
                timeout_s=120,
            )
            if not result.tool_calls:
                reply = result.message.content.strip()
                self.messages.append(Message(role="assistant", content=reply))
                return reply
            self.messages.append(
                Message(
                    role="assistant", content=result.message.content, tool_calls=result.tool_calls
                )
            )
            for call in result.tool_calls:
                self.messages.append(self._run_tool(call.id, call.name, dict(call.arguments)))
        reply = "I stopped after several tool calls. Ask me to continue."
        self.messages.append(Message(role="assistant", content=reply))
        return reply

    def _run_tool(self, call_id: str, name: str, arguments: dict[str, object]) -> Message:
        tool = self._tools.get(name)
        if tool is None:
            return self._tool_message(call_id, f"tool {name} is not available")
        try:
            require_permission(self._workspace_ceiling, tool.permission)
            require_permission(self._role_ceiling, tool.permission)
        except PermissionDenied as exc:
            return self._tool_message(call_id, str(exc))
        if tool.permission != Permission.read and not self._approver(name, arguments):
            return self._tool_message(call_id, "the operator rejected this action")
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
