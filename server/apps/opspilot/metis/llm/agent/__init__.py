"""Agent 包入口。

请求类型按需加载，避免 ``node`` 与本包互相导入。
"""

from typing import Any

__all__ = [
    "DeepAgentRequest",
    "DeepAgentResponse",
]

_DEEP_AGENT_EXPORTS = frozenset(__all__)


def __getattr__(name: str) -> Any:
    if name in _DEEP_AGENT_EXPORTS:
        from apps.opspilot.metis.llm.agent import deep_agent as _deep_agent

        return getattr(_deep_agent, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
