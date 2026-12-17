"""用 mcp SDK 连接远端或 stdio 服务，并把每个工具包成可 invoke 的对象。"""

import asyncio
import concurrent.futures
import json
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.sse import sse_client
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamablehttp_client


class _Schema:
    def __init__(self, raw: dict[str, Any]) -> None:
        self._raw = raw

    def model_json_schema(self) -> dict[str, Any]:
        return self._raw

    def schema(self) -> dict[str, Any]:
        return self._raw


class McpTool:
    def __init__(self, name: str, description: str, input_schema: dict[str, Any], connection: dict[str, Any]) -> None:
        self.name = name
        self.description = description or ""
        self.input_schema = input_schema or {"type": "object", "properties": {}}
        self.args_schema = _Schema(self.input_schema)
        self.args = dict(self.input_schema.get("properties") or {})
        self.metadata: dict[str, Any] = {}
        self.connection = connection

    def invoke(self, arguments: Any = None, config: Any = None) -> str:
        payload = arguments if isinstance(arguments, dict) else {}
        if payload.get("type") == "tool_call" and isinstance(payload.get("args"), dict):
            payload = payload["args"]
        return _run(self._call(payload))

    async def _call(self, arguments: dict[str, Any]) -> str:
        async with open_session(self.connection) as session:
            await session.initialize()
            result = await session.call_tool(self.name, arguments)
        return _tool_text(result)


class McpServerClient:
    def __init__(self, connections: dict[str, dict[str, Any]] | None = None) -> None:
        self.connections = dict(connections or {})

    async def get_tools(self) -> list[McpTool]:
        tools: list[McpTool] = []
        for connection in self.connections.values():
            async with open_session(connection) as session:
                await session.initialize()
                cursor = None
                while True:
                    page = await session.list_tools(cursor=cursor) if cursor else await session.list_tools()
                    for tool in page.tools:
                        tools.append(
                            McpTool(
                                tool.name,
                                tool.description or "",
                                dict(tool.inputSchema or {}),
                                connection,
                            )
                        )
                    cursor = getattr(page, "nextCursor", None) or None
                    if not cursor:
                        break
        return tools


@asynccontextmanager
async def open_session(connection: dict[str, Any]):
    transport = str(connection.get("transport") or "")
    if transport == "stdio":
        params = StdioServerParameters(command=str(connection.get("command") or ""), args=list(connection.get("args") or []))
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            yield session
        return
    headers = connection.get("headers")
    timeout = float(connection.get("timeout") or 30)
    if transport == "sse":
        async with sse_client(str(connection.get("url") or ""), headers, timeout, 60 * 5) as (read, write), ClientSession(read, write) as session:
            yield session
        return
    if transport == "streamable_http":
        async with (
            streamablehttp_client(str(connection.get("url") or ""), headers, timedelta(seconds=timeout), timedelta(seconds=60 * 5)) as (
                read,
                write,
                _,
            ),
            ClientSession(read, write) as session,
        ):
            yield session
        return
    raise ValueError(f"unsupported mcp transport {transport}")


def _run(coro):
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _tool_text(result: Any) -> str:
    parts = []
    for block in getattr(result, "content", None) or []:
        text = getattr(block, "text", None)
        if isinstance(text, str) and text:
            parts.append(text)
    if parts:
        return "\n".join(parts)
    structured = getattr(result, "structuredContent", None)
    if structured is not None:
        return json.dumps(structured, ensure_ascii=False)
    return ""
