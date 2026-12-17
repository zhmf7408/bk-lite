"""OpenAI SSE 与 AGUI 流式协议的可见内容/思考内容契约。"""

import json
import logging

import pydantic.root_model  # noqa: F401
import pytest

from apps.opspilot.utils import agui_chat, sse_chat, stream_common

pytestmark = pytest.mark.unit


def parse_sse(line):
    assert line.startswith("data: ")
    return json.loads(line[6:])


def test_think_filter_hides_tagged_reasoning_and_preserves_visible_text():
    state = ("", False, True, True)
    output, buffer, in_think, first, has_tags = stream_common.process_think_content(
        "<think>inspect internal state",
        state[0],
        state[1],
        state[2],
        False,
        state[3],
    )
    assert output == ""
    assert in_think is True

    output, buffer, in_think, first, has_tags = stream_common.process_think_content(
        "</think>database is healthy and ready",
        buffer,
        in_think,
        first,
        False,
        has_tags,
    )

    assert "inspect internal state" not in output
    assert output + buffer == "database is healthy and ready"
    assert in_think is False


def test_think_split_emits_reasoning_and_visible_channels_separately():
    visible, thinking, buffer, in_think, first, has_tags = stream_common.split_think_content(
        "preface<think>check logs</think>service healthy",
        "",
        False,
        True,
        True,
    )

    assert visible == "prefaceservice healthy"
    assert thinking == "check logs"
    assert buffer == ""
    assert in_think is False
    assert first is False
    assert has_tags is True


def test_think_passthrough_keeps_content_when_visibility_enabled():
    result = stream_common.process_think_content(
        "<think>visible reasoning</think>",
        "",
        False,
        True,
        True,
        True,
    )

    assert result[0] == "<think>visible reasoning</think>"
    assert result[3] is False


@pytest.mark.asyncio
async def test_openai_agent_stream_filters_thinking_and_replays_custom_events():
    class Graph:
        async def agui_stream(self, _request, token_usage_accumulator=None):
            yield "event: ignored\n\n"
            yield "data: not-json\n\n"
            yield 'data: {"type":"CUSTOM","name":"browser_step","step":1}\n\n'
            yield ('data: {"type":"TEXT_MESSAGE_CONTENT",' '"delta":"<think>internal</think>database healthy"}\n\n')

    events = []
    async for item in sse_chat._generate_agent_stream(
        Graph(),
        {"message": "inspect"},
        "ops",
        show_think=False,
    ):
        events.append(item)

    chunks = [parse_sse(item) for item in events if isinstance(item, str) and '"chat.completion.chunk"' in item]
    visible = "".join(chunk["choices"][0]["delta"]["content"] for chunk in chunks)
    assert "internal" not in visible
    assert visible == "database healthy"
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"
    assert any(isinstance(item, str) and '"browser_step"' in item for item in events)
    assert events[-1] == (
        "STATS",
        "<think>internal</think>database healthy",
        {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "completion_tokens_details": {
                "reasoning_tokens": 0,
                "accepted_prediction_tokens": 0,
                "rejected_prediction_tokens": 0,
            },
        },
    )


@pytest.mark.asyncio
async def test_openai_stream_keeps_proxy_keepalive_and_omits_the_custom_event():
    class Graph:
        async def agui_stream(self, _request, token_usage_accumulator=None):
            yield ": keepalive\n\n"
            yield 'data: {"type":"CUSTOM","name":"stream_keepalive","value":{"phase":"codex_turn"}}\n\n'
            yield 'data: {"type":"TEXT_MESSAGE_CONTENT","delta":"磁盘正常"}\n\n'

    events = [
        event
        async for event in sse_chat._generate_agent_stream(
            Graph(),
            {},
            "ops",
            show_think=False,
        )
    ]

    assert events[0] == ": keepalive\n\n"
    rendered = "".join(item for item in events if isinstance(item, str))
    assert "stream_keepalive" not in rendered
    chunks = [parse_sse(item) for item in events if isinstance(item, str) and item.startswith("data: ")]
    visible = "".join(chunk["choices"][0]["delta"]["content"] for chunk in chunks)
    assert visible == "磁盘正常"


@pytest.mark.asyncio
async def test_openai_agent_stream_maps_runtime_errors_to_terminal_chunk(caplog):
    sentinel = "SENTINEL-STREAM-BODY"

    class BrokenGraph:
        async def agui_stream(self, _request, token_usage_accumulator=None):
            raise RuntimeError(sentinel)
            yield  # pragma: no cover

    caplog.set_level(logging.DEBUG, logger="opspilot")
    events = [
        event
        async for event in sse_chat._generate_agent_stream(
            BrokenGraph(),
            {},
            "ops",
            show_think=False,
        )
    ]

    error = parse_sse(events[0])
    assert error["choices"][0]["finish_reason"] == "stop"
    assert error["choices"][0]["delta"]["content"] == sentinel
    records = [record for record in caplog.records if record.msg == "event=openai_stream_failed failed_stage=agent_stream error_type=%s"]
    assert len(records) == 1
    assert records[0].args == ("RuntimeError",)
    formatted = logging.Formatter().format(records[0])
    assert sentinel not in records[0].getMessage()
    assert sentinel not in formatted
    assert records[0].exc_info[0].__name__ == "SafeLogException"
    assert events[-1][0] == "STATS"
    assert events[-1][1] == ""
    assert events[-1][2]["prompt_tokens"] == 0


@pytest.mark.asyncio
async def test_openai_stream_stop_chunk_carries_one_usage_record():
    class Graph:
        async def agui_stream(self, _request, token_usage_accumulator=None):
            token_usage_accumulator.add_reported_call(11, 4)
            yield 'data: {"type":"TEXT_MESSAGE_CONTENT","delta":"磁盘正常"}\n\n'

    events = [
        event
        async for event in sse_chat._generate_agent_stream(
            Graph(),
            {},
            "ops",
            show_think=False,
        )
    ]
    chunks = [parse_sse(item) for item in events if isinstance(item, str) and '"chat.completion.chunk"' in item]
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"
    assert chunks[-1]["usage"]["prompt_tokens"] == 11
    assert chunks[-1]["usage"]["completion_tokens"] == 4
    assert chunks[-1]["usage"]["total_tokens"] == 15
    assert "usage" not in chunks[0]
    assert events[-1][2]["total_tokens"] == 15


@pytest.mark.asyncio
async def test_openai_stream_setup_failure_keeps_the_provider_message(monkeypatch, caplog):
    payload = '{"error": {"message": "invalid api key"}}'

    def boom(_params):
        raise RuntimeError(payload)

    monkeypatch.setattr(sse_chat, "_prepare_stream_prerequisites", boom)
    caplog.set_level(logging.DEBUG, logger="opspilot")
    events = [
        event
        async for event in sse_chat.create_stream_generator(
            {"locale": "zh-Hans"},
            "ops",
            {},
            None,
            "hi",
        )
    ]

    error = parse_sse(events[0])
    assert error["choices"][0]["delta"]["content"] == "invalid api key"
    records = [record for record in caplog.records if record.msg == "event=openai_stream_failed failed_stage=stream_setup error_type=%s"]
    assert len(records) == 1
    assert records[0].args == ("RuntimeError",)
    formatted = logging.Formatter().format(records[0])
    assert "invalid api key" not in records[0].getMessage()
    assert "invalid api key" not in formatted
    assert records[0].exc_info[0].__name__ == "SafeLogException"


@pytest.mark.asyncio
async def test_agui_setup_failure_keeps_the_provider_message(monkeypatch, caplog):
    monkeypatch.setattr(agui_chat, "try_commit_conversation_skill_package", lambda _params: None)
    payload = '{"error": {"message": "invalid api key"}}'

    def boom(_params):
        raise RuntimeError(payload)

    monkeypatch.setattr(agui_chat, "_prepare_agui_chat_kwargs", boom)
    caplog.set_level(logging.DEBUG, logger="opspilot")
    events = [
        event
        async for event in agui_chat._generate_agui_stream(
            {"locale": "zh-Hans"},
            "ops",
            1,
            False,
            {},
            {},
            None,
            "hi",
            None,
            None,
        )
    ]

    error = parse_sse(events[0])
    assert error["type"] == "ERROR"
    assert error["error"] == "invalid api key"
    assert error["error_code"] == "LLM_AUTH"
    assert "无法连接" not in error["error"]
    records = [
        record for record in caplog.records if record.msg == "event=agui_stream_failed failed_stage=agui_stream error_type=%s classification=%s"
    ]
    assert len(records) == 1
    assert records[0].args == ("RuntimeError", "LLM_AUTH")
    formatted = logging.Formatter().format(records[0])
    assert "invalid api key" not in formatted


class _RetiredVendor:
    vendor_type = "anthropic"


class _RetiredModel:
    vendor_id = 7
    vendor = _RetiredVendor()
    protocol_type = "openai"


@pytest.mark.asyncio
async def test_openai_stream_retired_protocol_skips_the_model(monkeypatch):
    monkeypatch.setattr(sse_chat, "conversation_skill_package_reply", lambda _params: None)
    monkeypatch.setattr(sse_chat.LLMModel.objects, "get", lambda *_args, **_kwargs: _RetiredModel())

    def boom(_params):
        raise AssertionError("format started")

    monkeypatch.setattr(sse_chat, "_prepare_stream_prerequisites", boom)
    events = [
        event
        async for event in sse_chat.create_stream_generator(
            {"llm_model": 7, "locale": "zh-Hans"},
            "ops",
            {},
            None,
            "同意",
        )
    ]

    chunks = [parse_sse(item) for item in events if isinstance(item, str)]
    assert chunks[0]["choices"][0]["delta"]["content"] == "这个技能使用的模型协议已停止支持。请把供应商改成 OpenAI 协议后再试。"
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"


@pytest.mark.asyncio
async def test_agui_retired_protocol_skips_the_model(monkeypatch):
    monkeypatch.setattr(agui_chat, "try_commit_conversation_skill_package", lambda _params: None)
    monkeypatch.setattr(agui_chat.LLMModel.objects, "get", lambda *_args, **_kwargs: _RetiredModel())

    def boom(_params):
        raise AssertionError("format started")

    monkeypatch.setattr(agui_chat, "_prepare_agui_chat_kwargs", boom)
    events = [
        event
        async for event in agui_chat._generate_agui_stream(
            {"llm_model": 7, "locale": "zh-Hans"},
            "ops",
            1,
            False,
            {},
            {},
            None,
            "同意",
            None,
            None,
        )
    ]

    payloads = [parse_sse(item) for item in events]
    text = "".join(item.get("delta", "") for item in payloads if item.get("type") == "TEXT_MESSAGE_CONTENT")
    assert text == "这个技能使用的模型协议已停止支持。请把供应商改成 OpenAI 协议后再试。"
    assert payloads[-1]["type"] == "RUN_FINISHED"


@pytest.mark.asyncio
async def test_openai_stream_confirm_is_the_commit_reply(monkeypatch):
    monkeypatch.setattr(sse_chat, "conversation_skill_package_reply", lambda _params: "已写入技能包")

    def boom(_params):
        raise AssertionError("codex started")

    monkeypatch.setattr(sse_chat, "_prepare_stream_prerequisites", boom)
    events = [
        event
        async for event in sse_chat.create_stream_generator(
            {"locale": "zh-Hans"},
            "ops",
            {},
            None,
            "确认写入",
        )
    ]

    chunks = [parse_sse(item) for item in events if isinstance(item, str)]
    assert chunks[0]["choices"][0]["delta"]["content"] == "已写入技能包"
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"


@pytest.mark.asyncio
async def test_error_stream_response_has_terminal_done_frame_and_headers():
    response = sse_chat.create_error_stream_response("invalid model")
    frames = [frame.decode() if isinstance(frame, bytes) else frame async for frame in response.streaming_content]

    assert json.loads(frames[0][6:]) == {
        "type": "RUN_ERROR",
        "result": False,
        "message": "invalid model",
        "error": True,
    }
    assert frames[1] == "data: [DONE]\n\n"
    assert response["Cache-Control"] == "no-cache, no-store, must-revalidate"
    assert response["X-Accel-Buffering"] == "no"


def test_agui_native_thinking_event_respects_model_capability_and_visibility():
    assert agui_chat._supports_thinking_events(type("Request", (), {"model": "qwen3-32b"})())
    state = agui_chat._init_agui_stream_state()
    hidden, _ = agui_chat._handle_agui_data_event(
        {
            "type": "THINKING_TEXT_MESSAGE_CONTENT",
            "delta": "secret reasoning",
            "timestamp": 10,
        },
        state,
        show_think=False,
        enable_thinking_split=True,
    )
    visible, _ = agui_chat._handle_agui_data_event(
        {
            "type": "THINKING_TEXT_MESSAGE_CONTENT",
            "delta": "visible reasoning",
            "timestamp": 11,
        },
        state,
        show_think=True,
        enable_thinking_split=True,
    )

    assert hidden == ""
    assert parse_sse(visible) == {
        "type": "THINKING",
        "delta": "visible reasoning",
        "timestamp": 11,
    }


def test_agui_post_tool_preamble_is_thinking_and_result_stays_visible():
    state = agui_chat._init_agui_stream_state()
    start, _ = agui_chat._handle_agui_data_event(
        {"type": "TEXT_MESSAGE_START", "message_id": "m-1"},
        state,
        show_think=True,
        enable_thinking_split=True,
    )
    content, _ = agui_chat._handle_agui_data_event(
        {
            "type": "TEXT_MESSAGE_CONTENT",
            "message_id": "m-1",
            "delta": "Thinking about the next tool",
        },
        state,
        show_think=True,
        enable_thinking_split=True,
    )
    _tool, flushed = agui_chat._handle_agui_data_event(
        {"type": "TOOL_CALL_START", "parent_message_id": "m-1"},
        state,
        show_think=True,
        enable_thinking_split=True,
    )
    assert parse_sse(start)["type"] == "TEXT_MESSAGE_START"
    assert content == ""
    assert parse_sse(flushed[0])["delta"] == "Thinking about the next tool"

    agui_chat._handle_agui_data_event(
        {"type": "TOOL_CALL_RESULT"},
        state,
        show_think=True,
        enable_thinking_split=True,
    )
    agui_chat._handle_agui_data_event(
        {"type": "TEXT_MESSAGE_START", "message_id": "m-2"},
        state,
        show_think=True,
        enable_thinking_split=True,
    )
    buffered, _ = agui_chat._handle_agui_data_event(
        {
            "type": "TEXT_MESSAGE_CONTENT",
            "message_id": "m-2",
            "delta": "根据工具结果，我已经获取到了状态。数据库健康。",
            "timestamp": 12,
        },
        state,
        show_think=True,
        enable_thinking_split=True,
    )
    _end, final_lines = agui_chat._handle_agui_data_event(
        {
            "type": "TEXT_MESSAGE_END",
            "message_id": "m-2",
            "timestamp": 13,
        },
        state,
        show_think=True,
        enable_thinking_split=True,
    )

    assert buffered == ""
    parsed = [parse_sse(line) for line in final_lines]
    assert parsed[0]["type"] == "THINKING"
    assert "根据工具结果" in parsed[0]["delta"]
    assert parsed[1]["type"] == "TEXT_MESSAGE_CONTENT"
    assert parsed[1]["delta"] == "数据库健康。"


def test_agui_hidden_thinking_strips_post_tool_meta_preamble():
    state = agui_chat._init_agui_stream_state()
    state["post_tool_result_seen"] = True
    agui_chat._handle_agui_data_event(
        {"type": "TEXT_MESSAGE_START", "message_id": "m-3"},
        state,
        show_think=False,
        enable_thinking_split=False,
    )
    agui_chat._handle_agui_data_event(
        {
            "type": "TEXT_MESSAGE_CONTENT",
            "message_id": "m-3",
            "delta": "根据返回结果，我已经完成检查。服务运行正常。",
        },
        state,
        show_think=False,
        enable_thinking_split=False,
    )
    _end, lines = agui_chat._handle_agui_data_event(
        {"type": "TEXT_MESSAGE_END", "message_id": "m-3"},
        state,
        show_think=False,
        enable_thinking_split=False,
    )

    assert [parse_sse(line)["delta"] for line in lines] == ["服务运行正常。"]
