"""意图分类走 ChatService 内部低温 hatch，不被对话温度钉死。"""

import logging
from types import SimpleNamespace

import pytest

from apps.opspilot.enum import SkillTypeChoices
from apps.opspilot.metis.llm.common.llm_client_factory import INTERNAL_SAMPLING_TEMPERATURE_KEY
from apps.opspilot.services.chat_service import ChatService
from apps.opspilot.utils.chat_flow_utils.nodes.intent.intent_classifier import INTENT_CLASSIFIER_TEMPERATURE, IntentClassifierNode

pytestmark = pytest.mark.unit


def _llm_model(model_name="gpt-4", protocol_type="openai"):
    return SimpleNamespace(
        openai_api_base="http://llm.example/v1",
        openai_api_key="key",
        model_name=model_name,
        protocol_type=protocol_type,
        vendor_id=None,
        pk=1,
        context_window_tokens=8_000,
    )


def _chat_kwargs(**overrides):
    data = {
        "user_message": "current-question",
        "chat_history": [],
        "conversation_window_size": 10,
        "skill_prompt": "system prompt",
        "skill_params": [],
        "temperature": 0.2,
        "user_id": 1,
        "skill_type": SkillTypeChoices.KNOWLEDGE_TOOL,
        "enable_suggest": False,
        "enable_query_rewrite": False,
    }
    data.update(overrides)
    return data


def _build_intent_params():
    node = IntentClassifierNode(SimpleNamespace(get_variable=lambda *_args, **_kwargs: ""))
    return node._build_llm_params(
        "intent-1",
        {"llmModel": 1, "classificationRules": ""},
        "服务器宕机了怎么办",
        {"user_id": "u1", "locale": "zh", "execution_id": "exec-1"},
        ["工单问题", "知识问答"],
    )


def test_intent_classifier_requests_internal_low_temperature():
    params = _build_intent_params()

    assert params["temperature"] == INTENT_CLASSIFIER_TEMPERATURE == 0.1
    assert params[INTERNAL_SAMPLING_TEMPERATURE_KEY] == 0.1
    assert "one_shot_completion" not in params


def test_intent_completion_uses_the_original_client(monkeypatch):
    captured = {}

    class Client:
        def invoke(self, messages):
            captured["messages"] = messages
            return SimpleNamespace(content="<think>hidden</think>工单问题", usage_metadata={"input_tokens": 4, "output_tokens": 2})

    def create_client(request, **_kwargs):
        captured["request"] = request
        captured["client_kwargs"] = _kwargs
        return Client()

    def refuse_agent(*_args, **_kwargs):
        raise AssertionError("intent classification started a skill turn")

    monkeypatch.setattr("apps.opspilot.services.chat_service.LLMModel.objects.get", lambda **_kwargs: _llm_model())
    monkeypatch.setattr("apps.opspilot.services.chat_service.LLMClientFactory.create_client", create_client)
    monkeypatch.setattr("apps.opspilot.services.chat_service.create_agent_instance", refuse_agent)

    params = _build_intent_params()
    params["skill_params"] = []
    params["chat_history"] = [
        {"event": "user", "message": "广州天气如何"},
        {"event": "bot", "message": "广州多云"},
        {"event": "user", "message": "服务器宕机了怎么办"},
    ]
    result, _doc_map, _title_map = ChatService.complete_once(params)

    assert result["success"] is True
    assert result["message"] == "工单问题"
    assert result["prompt_tokens"] == 4
    assert result["completion_tokens"] == 2
    assert captured["request"].temperature == 0.1
    assert captured["client_kwargs"]["isolated"] is True
    texts = [message.content for message in captured["messages"]]
    assert "只返回意图名称本身" in texts[0]
    assert "广州天气如何" in texts
    assert "广州多云" in texts
    assert texts[-1] == "服务器宕机了怎么办"
    assert texts.count("服务器宕机了怎么办") == 1


def test_intent_completion_forces_openai_protocol_for_legacy_anthropic(monkeypatch):
    captured = {}

    class Client:
        def invoke(self, _messages):
            return SimpleNamespace(content="工单问题", usage_metadata={"input_tokens": 1, "output_tokens": 1})

    def create_client(request, **_kwargs):
        captured["request"] = request
        return Client()

    monkeypatch.setattr(
        "apps.opspilot.services.chat_service.LLMModel.objects.get",
        lambda **_kwargs: _llm_model(protocol_type="anthropic"),
    )
    monkeypatch.setattr("apps.opspilot.services.chat_service.LLMClientFactory.create_client", create_client)

    params = _build_intent_params()
    params["skill_params"] = []
    result, _doc_map, _title_map = ChatService.complete_once(params)

    assert result["success"] is True
    assert captured["request"].protocol_type == "openai"


def test_intent_completion_failure_log_keeps_the_traceback_and_drops_the_body(monkeypatch, caplog):
    sentinel = "SENTINEL-PROVIDER-BODY"

    class Client:
        def invoke(self, _messages):
            raise RuntimeError(sentinel)

    monkeypatch.setattr("apps.opspilot.services.chat_service.LLMModel.objects.get", lambda **_kwargs: _llm_model())
    monkeypatch.setattr(
        "apps.opspilot.services.chat_service.LLMClientFactory.create_client",
        lambda *_args, **_kwargs: Client(),
    )

    params = _build_intent_params()
    params["skill_params"] = []
    caplog.set_level(logging.DEBUG, logger="opspilot")
    result, _doc_map, _title_map = ChatService.complete_once(params)

    assert result["success"] is False
    assert result["error_type"] == "RuntimeError"
    assert sentinel in result["error"]
    records = [
        record for record in caplog.records if record.msg == "event=completion_once_failed execution_id=%s failed_stage=completion error_type=%s"
    ]
    assert len(records) == 1
    record = records[0]
    assert record.levelno == logging.ERROR
    assert record.args[1] == "RuntimeError"
    rendered = record.getMessage()
    formatted = logging.Formatter().format(record)
    assert "failed_stage=completion" in rendered
    assert "error_type=RuntimeError" in rendered
    assert sentinel not in rendered
    assert sentinel not in formatted
    frames = []
    traceback = record.exc_info[2]
    while traceback is not None:
        frames.append(traceback.tb_frame.f_code.co_name)
        traceback = traceback.tb_next
    assert frames[-1] == "invoke"
    assert record.exc_info[0].__name__ == "SafeLogException"
    assert str(record.exc_info[1]) == "RuntimeError"


@pytest.mark.django_db
def test_forged_one_shot_flag_stays_on_the_skill_loop(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("forged flag left the skill loop")

    monkeypatch.setattr(ChatService, "complete_once", staticmethod(refuse))

    with pytest.raises(Exception) as caught:
        ChatService.invoke_chat(
            {
                "llm_model": 1,
                "one_shot_completion": True,
                "user_message": "hi",
                "skill_prompt": "x",
                "skill_type": SkillTypeChoices.BASIC_TOOL,
                "user_id": "u",
                "chat_history": [],
            }
        )

    assert "forged flag" not in str(caught.value)


def test_format_chat_server_kwargs_pins_user_chat_temperature_and_ignores_slider():
    chat_kwargs, _, _ = ChatService.format_chat_server_kwargs(_chat_kwargs(temperature=0.2), _llm_model())

    assert chat_kwargs["temperature"] == 1.0
    assert INTERNAL_SAMPLING_TEMPERATURE_KEY not in chat_kwargs


def test_intent_internal_temperature_survives_chat_service_format():
    params = _build_intent_params()
    params["skill_params"] = []

    chat_kwargs, _, _ = ChatService.format_chat_server_kwargs(params, _llm_model("gpt-4"))

    assert chat_kwargs["temperature"] == 0.1


def test_format_chat_server_kwargs_omits_pinned_temperature_for_fixed_unit_model():
    chat_kwargs, _, _ = ChatService.format_chat_server_kwargs(_chat_kwargs(), _llm_model("kimi-k2"))

    assert chat_kwargs["temperature"] is None


def test_intent_internal_temperature_omitted_for_fixed_unit_model():
    params = _build_intent_params()
    params["skill_params"] = []

    chat_kwargs, _, _ = ChatService.format_chat_server_kwargs(params, _llm_model("gpt-5-mini"))

    assert chat_kwargs["temperature"] is None


def test_intent_prompt_omits_reply_language():
    params = _build_intent_params()
    params["skill_params"] = []

    chat_kwargs, _, _ = ChatService.format_chat_server_kwargs(params, _llm_model())
    prompt = chat_kwargs["system_message_prompt"]

    assert "只返回意图名称本身" in prompt
    assert "请用简体中文回复" not in prompt
    assert "Reply in English" not in prompt


def test_reply_language_follows_page_locale():
    en_kwargs, _, _ = ChatService.format_chat_server_kwargs(_chat_kwargs(locale="en"), _llm_model())
    zh_kwargs, _, _ = ChatService.format_chat_server_kwargs(_chat_kwargs(locale="zh-Hans"), _llm_model())

    assert en_kwargs["system_message_prompt"].startswith("system prompt")
    assert "Reply in English" in en_kwargs["system_message_prompt"]
    assert zh_kwargs["system_message_prompt"].startswith("system prompt")
    assert "请用简体中文回复" in zh_kwargs["system_message_prompt"]


def test_wecom_reply_language_follows_the_user_message():
    kwargs, _, _ = ChatService.format_chat_server_kwargs(
        _chat_kwargs(locale="en", reply_language="match_user"),
        _llm_model(),
    )

    prompt = kwargs["system_message_prompt"]
    assert "消息中有中文就用简体中文" in prompt
    assert "Reply in English" not in prompt
