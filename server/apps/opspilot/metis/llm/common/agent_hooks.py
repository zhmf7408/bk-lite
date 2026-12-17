"""旧代理中间件还在被直接调用。这里只留下它们读取的请求和响应形状。"""

from typing import Any


class AgentMiddleware:
    pass


AgentState = dict


def ensure_config(config: Any = None) -> dict:
    if not isinstance(config, dict):
        config = {}
    config.setdefault("configurable", {})
    return config


class HumanInTheLoopMiddleware(AgentMiddleware):
    def __init__(self, interrupt_on: Any = None, **kwargs: Any) -> None:
        self.interrupt_on = interrupt_on
        self.kwargs = kwargs


class ModelRequest:
    def __init__(
        self,
        model: Any = None,
        messages: list[Any] | None = None,
        system_message: Any = None,
        tools: list[Any] | None = None,
        state: Any = None,
        runtime: Any = None,
        **extra: Any,
    ) -> None:
        self.model = model
        self.messages = list(messages or [])
        self.system_message = system_message
        self.tools = list(tools or [])
        self.state = {} if state is None else state
        self.runtime = runtime
        self.extra = dict(extra)
        for key, value in extra.items():
            setattr(self, key, value)

    def override(self, **update: Any) -> "ModelRequest":
        payload = {
            "model": self.model,
            "messages": list(self.messages),
            "system_message": self.system_message,
            "tools": list(self.tools),
            "state": self.state,
            "runtime": self.runtime,
            **self.extra,
        }
        payload.update(update)
        known = ("model", "messages", "system_message", "tools", "state", "runtime")
        return ModelRequest(**{key: payload.pop(key) for key in known}, **payload)


class ModelResponse:
    def __init__(self, result: list[Any] | None = None, **extra: Any) -> None:
        self.result = list(result or [])
        for key, value in extra.items():
            setattr(self, key, value)


def hook_config(**_config: Any):
    def decorate(func):
        return func

    return decorate


class OutputParserException(Exception):
    pass


def dispatch_custom_event(name: str, data: Any = None, *, config: Any = None) -> None:
    return None


async def adispatch_custom_event(name: str, data: Any = None, *, config: Any = None) -> None:
    return None


def create_agent(*_args: Any, **_kwargs: Any):
    raise RuntimeError("分步执行图已删除，技能对话走 Codex。")


class FakeMessagesListChatModel:
    def __init__(self, responses: list[Any] | None = None, **kwargs: Any) -> None:
        self.responses = list(responses or [])
        for key, value in kwargs.items():
            setattr(self, key, value)

    def bind_tools(self, tools: Any = None, **kwargs: Any):
        return self

    def invoke(self, *_args: Any, **_kwargs: Any):
        raise RuntimeError("分步执行图已删除，技能对话走 Codex。")
