"""LLMClientFactory：协议路由、thinking 参数、隔离客户端。"""
import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from apps.opspilot.metis.llm.chain.entity import BasicLLMRequest
from apps.opspilot.metis.llm.common.chat_message import HumanMessage
from apps.opspilot.metis.llm.common.llm_client_factory import LLMClientFactory, RetiredProtocolError

pytestmark = pytest.mark.unit


def _request(**kwargs):
    data = dict(
        openai_api_base="http://llm.local",
        openai_api_key="k",
        model="gpt-4o",
        protocol_type="openai",
        temperature=0.2,
        extra_config={"show_think": True},
    )
    data.update(kwargs)
    return BasicLLMRequest(**data)


def test_create_client_openai_qwen_deepseek_and_isolated(monkeypatch):
    monkeypatch.setattr(
        "apps.opspilot.metis.llm.common.llm_client_factory.SSRFValidator.validate_llm_endpoint",
        lambda *a, **k: None,
    )

    qwen = LLMClientFactory.create_client(_request(model="Qwen2.5-72B"), isolated=True)
    assert qwen.callbacks is None
    assert qwen.extra_body["enable_thinking"] is True
    assert qwen.temperature == 0.2

    kimi = LLMClientFactory.create_client(_request(model="kimi-k2", temperature=0.7))
    assert kimi.temperature is None

    deepseek = LLMClientFactory.create_client(_request(model="deepseek-chat", extra_config={"show_think": False}))
    assert deepseek.extra_body["thinking"] == {"type": "disabled"}


def test_create_client_anthropic_and_compatible(monkeypatch):
    monkeypatch.setattr(
        "apps.opspilot.metis.llm.common.llm_client_factory.SSRFValidator.validate_llm_endpoint",
        lambda *a, **k: None,
    )
    with pytest.raises(RetiredProtocolError, match="模型协议已停止支持"):
        LLMClientFactory.create_client(_request(protocol_type="anthropic", model="claude-3", openai_api_base="https://api.openai.com"))
    with pytest.raises(RetiredProtocolError, match="模型协议已停止支持"):
        LLMClientFactory.create_client(_request(protocol_type="anthropic", vendor_type="deepseek", model="deepseek-v3"))


def test_create_isolated_clients_and_invoke(monkeypatch):
    monkeypatch.setattr(
        "apps.opspilot.metis.llm.common.llm_client_factory.SSRFValidator.validate_llm_endpoint",
        lambda *a, **k: None,
    )
    openai_cls = MagicMock(name="OpenAI")
    monkeypatch.setattr("apps.opspilot.metis.llm.common.llm_client_factory.OpenAI", openai_cls)

    openai_client = LLMClientFactory.create_isolated_client(_request())
    assert openai_client is openai_cls.return_value
    openai_cls.assert_called_once()
    assert openai_cls.call_args.kwargs["base_url"] == "http://llm.local"

    with pytest.raises(RetiredProtocolError, match="模型协议已停止支持"):
        LLMClientFactory.create_isolated_client(_request(protocol_type="anthropic", openai_api_base=""))

    openai_cls.return_value.chat.completions.create.return_value = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="rewritten"))]
    )
    text = LLMClientFactory.invoke_isolated(_request(), [HumanMessage(content="hi")])
    assert text == "rewritten"
    payload = openai_cls.return_value.chat.completions.create.call_args.kwargs
    assert payload["messages"][0] == {"role": "user", "content": "hi"}
    assert payload["temperature"] == 0.2


def test_create_client_passes_explicit_none_temperature_for_fixed_unit_openai(monkeypatch):
    monkeypatch.setattr(
        "apps.opspilot.metis.llm.common.llm_client_factory.SSRFValidator.validate_llm_endpoint",
        lambda *a, **k: None,
    )
    assert LLMClientFactory.create_client(_request(model="kimi-k2", temperature=0.2)).temperature is None
    assert LLMClientFactory.create_client(_request(model="o1", temperature=0.7)).temperature is None
    assert LLMClientFactory.create_client(_request(model="o1-mini", temperature=0.7)).temperature is None


@pytest.mark.parametrize("model", ["o1", "o1-mini"])
def test_create_client_o1_omits_temperature_from_the_request(monkeypatch, model):
    """固定值模型不把 temperature 写进请求。"""
    monkeypatch.setattr(
        "apps.opspilot.metis.llm.common.llm_client_factory.SSRFValidator.validate_llm_endpoint",
        lambda *a, **k: None,
    )
    llm = LLMClientFactory.create_client(_request(model=model, temperature=0.7))
    assert llm.temperature is None
    assert "temperature" not in llm._call_kwargs([{"role": "user", "content": "hi"}])


def test_create_client_omits_temperature_for_anthropic_fixed_unit_models(monkeypatch):
    monkeypatch.setattr(
        "apps.opspilot.metis.llm.common.llm_client_factory.SSRFValidator.validate_llm_endpoint",
        lambda *a, **k: None,
    )
    with pytest.raises(RetiredProtocolError):
        LLMClientFactory.create_client(_request(protocol_type="anthropic", model="gpt-5-mini", temperature=0.2))
    with pytest.raises(RetiredProtocolError):
        LLMClientFactory.create_client(_request(protocol_type="anthropic", vendor_type="deepseek", model="kimi-k2", temperature=0.2))


def test_create_client_gemma_and_openai_without_extra_body(monkeypatch):
    monkeypatch.setattr(
        "apps.opspilot.metis.llm.common.llm_client_factory.SSRFValidator.validate_llm_endpoint",
        lambda *a, **k: None,
    )

    gemma = LLMClientFactory.create_client(_request(model="gemma-4-27b", extra_config={"show_think": False}))
    assert gemma.extra_body["chat_template_kwargs"] == {"enable_thinking": False}
    assert gemma.callbacks is not None


def test_create_client_anthropic_deepseek_thinking(monkeypatch):
    monkeypatch.setattr(
        "apps.opspilot.metis.llm.common.llm_client_factory.SSRFValidator.validate_llm_endpoint",
        lambda *a, **k: None,
    )
    with pytest.raises(RetiredProtocolError):
        LLMClientFactory.create_client(_request(protocol_type="anthropic", model="deepseek-chat", extra_config={"show_think": False}))


def test_invoke_isolated_openai_roles_and_model_extras(monkeypatch):
    monkeypatch.setattr(
        "apps.opspilot.metis.llm.common.llm_client_factory.SSRFValidator.validate_llm_endpoint",
        lambda *a, **k: None,
    )
    openai_cls = MagicMock(name="OpenAI")
    openai_cls.return_value.chat.completions.create.return_value = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))])
    monkeypatch.setattr("apps.opspilot.metis.llm.common.llm_client_factory.OpenAI", openai_cls)

    other = SimpleNamespace(type="assistant", content="prev")
    text = LLMClientFactory.invoke_isolated(
        _request(model="Qwen2.5", extra_config={"show_think": False}),
        [HumanMessage(content="q"), {"role": "user", "content": "dict"}, other],
    )
    assert text == "ok"
    kwargs = openai_cls.return_value.chat.completions.create.call_args.kwargs
    assert kwargs["messages"] == [
        {"role": "user", "content": "q"},
        {"role": "user", "content": "dict"},
        {"role": "assistant", "content": "prev"},
    ]
    assert kwargs["extra_body"] == {
        "enable_thinking": False,
        "chat_template_kwargs": {"enable_thinking": False},
    }

    LLMClientFactory.invoke_isolated(_request(model="deepseek-v3", extra_config={"show_think": False}), [HumanMessage(content="x")])
    assert openai_cls.return_value.chat.completions.create.call_args.kwargs["extra_body"] == {
        "enable_thinking": False,
        "thinking": {"type": "disabled"},
    }
    LLMClientFactory.invoke_isolated(_request(model="gemma-3", extra_config={"show_think": False}), [HumanMessage(content="x")])
    assert openai_cls.return_value.chat.completions.create.call_args.kwargs["extra_body"]["chat_template_kwargs"] == {"enable_thinking": False}


def test_invoke_isolated_rejects_anthropic_protocol(monkeypatch):
    monkeypatch.setattr(
        "apps.opspilot.metis.llm.common.llm_client_factory.SSRFValidator.validate_llm_endpoint",
        lambda *a, **k: None,
    )
    with pytest.raises(RetiredProtocolError, match="模型协议已停止支持"):
        LLMClientFactory.invoke_isolated(
            _request(protocol_type="anthropic", openai_api_base="https://api.openai.com"),
            [HumanMessage(content="hi")],
        )


def test_each_stream_builds_a_fresh_async_client(monkeypatch):
    """每次流式调用新建异步客户端。不复用上一轮事件循环里的连接。"""
    monkeypatch.setattr(
        "apps.opspilot.metis.llm.common.llm_client_factory.SSRFValidator.validate_llm_endpoint",
        lambda *a, **k: None,
    )
    built = []

    class FakeAsync:
        def __init__(self, **kwargs):
            built.append(kwargs)

        async def _create(self, **kwargs):
            async def chunks():
                if False:
                    yield None

            return chunks()

        def __init_chat__(self):
            return None

    def factory(**kwargs):
        client = FakeAsync(**kwargs)
        client.chat = SimpleNamespace(completions=SimpleNamespace(create=client._create))
        return client

    monkeypatch.setattr("apps.opspilot.metis.llm.common.llm_client_factory.AsyncOpenAI", factory)
    client = LLMClientFactory.create_client(_request())

    async def drain():
        async for _chunk in client.astream([{"role": "user", "content": "hi"}]):
            pass

    asyncio.run(drain())
    asyncio.run(drain())
    assert len(built) == 2
