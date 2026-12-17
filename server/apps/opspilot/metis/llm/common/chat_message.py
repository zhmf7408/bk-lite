"""技能对话里的消息。角色写在 type 上。"""

from typing import Any

_KNOWN = {
    "name",
    "tool_calls",
    "tool_call_id",
    "artifact",
    "response_metadata",
    "status",
    "id",
    "additional_kwargs",
    "usage_metadata",
}


class ChatMessage:
    def __init__(self, content: Any = "", *, role: str, **kwargs: Any) -> None:
        extra = {key: value for key, value in kwargs.items() if key not in _KNOWN}
        additional = dict(kwargs.get("additional_kwargs") or {})
        additional.update(extra)
        self.type = role
        self.content = content
        self.name = kwargs.get("name")
        self.tool_calls = list(kwargs.get("tool_calls") or [])
        self.tool_call_id = kwargs.get("tool_call_id") or ""
        self.artifact = kwargs.get("artifact")
        self.response_metadata = dict(kwargs.get("response_metadata") or {})
        self.status = kwargs.get("status") or "success"
        self.id = kwargs.get("id")
        self.additional_kwargs = additional
        self.usage_metadata = kwargs.get("usage_metadata")

    @property
    def text(self) -> str:
        if isinstance(self.content, str):
            return self.content
        return str(self.content or "")

    def model_copy(self, *, update: dict[str, Any] | None = None) -> "ChatMessage":
        payload = {
            "content": self.content,
            "role": self.type,
            "name": self.name,
            "tool_calls": list(self.tool_calls),
            "tool_call_id": self.tool_call_id,
            "artifact": self.artifact,
            "response_metadata": dict(self.response_metadata),
            "status": self.status,
            "id": self.id,
            "additional_kwargs": dict(self.additional_kwargs),
            "usage_metadata": self.usage_metadata,
        }
        for key, value in (update or {}).items():
            if key == "type":
                payload["role"] = value
            else:
                payload[key] = value
        return type(self)(**payload)


class AIMessage(ChatMessage):
    def __init__(self, content: Any = "", **kwargs: Any) -> None:
        kwargs.setdefault("role", "ai")
        super().__init__(content, **kwargs)


class HumanMessage(ChatMessage):
    def __init__(self, content: Any = "", **kwargs: Any) -> None:
        kwargs.setdefault("role", "human")
        super().__init__(content, **kwargs)


class SystemMessage(ChatMessage):
    def __init__(self, content: Any = "", **kwargs: Any) -> None:
        kwargs.setdefault("role", "system")
        super().__init__(content, **kwargs)


class ToolMessage(ChatMessage):
    def __init__(self, content: Any = "", **kwargs: Any) -> None:
        kwargs.setdefault("role", "tool")
        super().__init__(content, **kwargs)


class AIMessageChunk(AIMessage):
    def __init__(self, content: Any = "", **kwargs: Any) -> None:
        kwargs["role"] = "AIMessageChunk"
        super().__init__(content, **kwargs)


BaseMessage = ChatMessage


def message_role(message: Any) -> str:
    role = str(getattr(message, "type", "") or "")
    if role == "AIMessageChunk":
        return "ai"
    if role in {"system", "human", "ai", "tool"}:
        return role
    return ""
