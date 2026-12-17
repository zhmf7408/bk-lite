"""LLM客户端工厂类,用于创建不同用途的LLM客户端"""

import os
from typing import Any

from openai import AsyncOpenAI, OpenAI, omit

from apps.core.utils.ssrf_validator import SSRFValidator
from apps.opspilot.metis.llm.chain.entity import BasicLLMRequest
from apps.opspilot.metis.llm.common.chat_message import ChatMessage
from apps.opspilot.metis.llm.common.vendor_tls import sdk_http_options

# Vendor test uses requests GET /models; chat uses the OpenAI Python SDK
# (User-Agent OpenAI/Python + X-Stainless-*). Some reverse proxies return
# 403 "Your request was blocked" for the SDK while curl/Postman still work.
_OPENAI_COMPAT_USER_AGENT = "curl/8.7.1"
_OPENAI_SDK_STAINLESS_HEADER_NAMES = (
    "X-Stainless-Lang",
    "X-Stainless-Package-Version",
    "X-Stainless-OS",
    "X-Stainless-Arch",
    "X-Stainless-Runtime",
    "X-Stainless-Runtime-Version",
    "X-Stainless-Async",
)


def openai_compat_sdk_headers() -> dict:
    """Native OpenAI() headers: curl UA and drop SDK fingerprint headers."""
    return {
        "User-Agent": _OPENAI_COMPAT_USER_AGENT,
        **{name: omit for name in _OPENAI_SDK_STAINLESS_HEADER_NAMES},
    }


def _build_openai_thinking_extra_body(model: str, show_think: bool) -> dict:
    """Build OpenAI-compatible ``extra_body`` toggles for thinking/reasoning mode.

    DeepSeek V4（含 ``deepseek-v4-flash``）默认开启 thinking。官方 API 用
    ``thinking.type``，DashScope 等兼容网关用 ``enable_thinking``；两边都写，
    避免 ``show_think=false`` 时仍默认思考并把旁白打进正文。

    未识别的模型不写这些字段，避免官方 OpenAI 因未知参数返回 400。
    ``suppress_default_thinking`` 只强制已识别、默认会开思考的厂商族写关闭字段，
    不会给未识别模型补 ``enable_thinking`` / ``thinking``。

    Qwen3 同类：DashScope 认顶层 ``enable_thinking``，vLLM / 本地 OpenAI 兼容
    服务只认 ``chat_template_kwargs.enable_thinking``。只写顶层字段会被静默忽略，
    思考占满 ``max_tokens`` 后 ``content`` 为空。网关模型 ID ``auto`` 按 Qwen 处理。
    """
    model_lower = (model or "").lower()
    if model_lower == "auto" or "qwen" in model_lower:
        return {
            "enable_thinking": show_think,
            "chat_template_kwargs": {"enable_thinking": show_think},
        }
    if "deepseek" in model_lower:
        return {
            "thinking": {"type": "enabled" if show_think else "disabled"},
            "enable_thinking": show_think,
        }
    if "gemma" in model_lower:
        return {"chat_template_kwargs": {"enable_thinking": show_think}}
    return {}


def _isolated_thinking_extra_body(request) -> dict:
    """Thinking flags for an isolated call.

    Known families that default thinking on get an explicit disable payload.
    ``suppress_default_thinking`` forces that disable payload even when
    ``show_think`` is set. Unrecognized models, including official OpenAI ids,
    stay empty so unknown ``enable_thinking`` / ``thinking`` keys cannot 400.
    """
    extra = request.extra_config or {}
    suppress = bool(extra.get("suppress_default_thinking"))
    show_think = False if suppress else bool(extra.get("show_think", False))
    return _build_openai_thinking_extra_body(request.model, show_think)


def _coerce_optional_int(value):
    try:
        if value is None:
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def _extract_reasoning_tokens(usage):
    """Read provider reasoning-token counts without dumping usage objects."""
    if usage is None:
        return None
    details = usage.get("completion_tokens_details") if isinstance(usage, dict) else getattr(usage, "completion_tokens_details", None)
    if isinstance(details, dict):
        reasoning = _coerce_optional_int(details.get("reasoning_tokens"))
        if reasoning is not None:
            return reasoning
    elif details is not None:
        reasoning = _coerce_optional_int(getattr(details, "reasoning_tokens", None))
        if reasoning is not None:
            return reasoning
    if isinstance(usage, dict):
        return _coerce_optional_int(usage.get("reasoning_tokens"))
    return _coerce_optional_int(getattr(usage, "reasoning_tokens", None))


def _isolated_usage_dict(usage) -> dict:
    if usage is None:
        return {}
    if isinstance(usage, dict):
        prompt_tokens = usage.get("prompt_tokens") or usage.get("input_tokens") or 0
        completion_tokens = usage.get("completion_tokens") or usage.get("output_tokens") or 0
    else:
        prompt_tokens = getattr(usage, "prompt_tokens", None) or getattr(usage, "input_tokens", None) or 0
        completion_tokens = getattr(usage, "completion_tokens", None) or getattr(usage, "output_tokens", None) or 0
    data = {
        "prompt_tokens": int(prompt_tokens or 0),
        "completion_tokens": int(completion_tokens or 0),
    }
    reasoning_tokens = _extract_reasoning_tokens(usage)
    if reasoning_tokens is not None:
        data["reasoning_tokens"] = reasoning_tokens
    return data


def _message_has_reasoning_content(message) -> bool:
    if message is None:
        return False
    for attr in ("reasoning_content", "reasoning"):
        raw = getattr(message, attr, None)
        if isinstance(raw, str) and raw.strip():
            return True
    extra = getattr(message, "model_extra", None)
    if isinstance(extra, dict):
        for key in ("reasoning_content", "reasoning"):
            raw = extra.get(key)
            if isinstance(raw, str) and raw.strip():
                return True
    return False


def _thinking_extra_body_flags(thinking_body):
    body = thinking_body or {}
    enable = body.get("enable_thinking") if "enable_thinking" in body else None
    if enable is not None:
        enable = bool(enable)
    template = body.get("chat_template_kwargs")
    template_enable = None
    if isinstance(template, dict) and "enable_thinking" in template:
        template_enable = bool(template.get("enable_thinking"))
    return enable, template_enable


def _attach_isolated_openai_result(request, *, thinking_body, finish_reason, usage, message, text):
    thinking_enable, thinking_template_enable = _thinking_extra_body_flags(thinking_body)
    extra = {
        **(request.extra_config or {}),
        "_isolated_finish_reason": finish_reason,
        "_isolated_output_truncated": str(finish_reason or "").casefold() in {"length", "max_tokens", "max_output_tokens", "token_limit"},
        "_isolated_thinking_enable": thinking_enable,
        "_isolated_thinking_template_enable": thinking_template_enable,
        "_isolated_has_reasoning_content": _message_has_reasoning_content(message),
        "_isolated_content_chars": len(text or ""),
    }
    usage_dict = _isolated_usage_dict(usage)
    if usage_dict:
        extra["_isolated_usage"] = usage_dict
    request.extra_config = extra


def _normalize_message_content(content) -> str:
    """Normalize provider message content into plain text.

    OpenAI-compatible gateways may return ``None``, a bare string, or a list of
    content parts. Anthropic returns a list of typed blocks. Callers that expect
    a string (Wiki build JSON parse) must not receive ``None``.
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
                continue
            if isinstance(item, dict):
                text = item.get("text")
                if text:
                    parts.append(str(text))
                continue
            text = getattr(item, "text", None)
            if text:
                parts.append(str(text))
        return "\n".join(part for part in parts if part)
    return str(content)


# 部分推理/新一代模型网关拒绝自定义 temperature（即使传 1 也会 400）。
_FIXED_UNIT_TEMPERATURE_PREFIXES = ("gpt-5", "o1", "o3", "o4-mini", "kimi", "moonshot", "k3")
DEFAULT_CHAT_TEMPERATURE = 1.0
# 用户对话忽略技能表/请求滑条，固定 DEFAULT_CHAT_TEMPERATURE。
# 内部节点（如意图分类）通过该键显式保留低温采样，仍经 resolve_gateway_temperature 省略。
INTERNAL_SAMPLING_TEMPERATURE_KEY = "internal_sampling_temperature"


def _normalize_llm_model_id(model_name: str) -> str:
    name = str(model_name or "").strip().lower()
    if "/" in name:
        name = name.rsplit("/", 1)[-1]
    return name


def _is_fixed_unit_temperature_model(model_name: str, vendor_type: str = "") -> bool:
    name = _normalize_llm_model_id(model_name)
    vendor = str(vendor_type or "").strip().lower()
    if vendor in {"kimi", "moonshot"}:
        return True
    for prefix in _FIXED_UNIT_TEMPERATURE_PREFIXES:
        if name == prefix or name.startswith(f"{prefix}-") or name.startswith(f"{prefix}."):
            return True
    return False


def resolve_gateway_temperature(model_name: str, requested: float | None, vendor_type: str = "") -> float | None:
    """Return the requested temperature, or None when the gateway rejects the field.

    None means omit ``temperature`` from the HTTP body. Sending the documented
    unit value (1) is not safer: some o1 / gpt-5 / Kimi gateways still 400.
    """
    if _is_fixed_unit_temperature_model(model_name, vendor_type):
        return None
    return requested


def _request_temperature(request: BasicLLMRequest) -> float | None:
    return resolve_gateway_temperature(request.model, request.temperature, getattr(request, "vendor_type", ""))


def _apply_temperature(call_kwargs: dict, request: BasicLLMRequest) -> None:
    temperature = _request_temperature(request)
    if temperature is not None:
        call_kwargs["temperature"] = temperature


def _is_unsupported_response_format_error(exc) -> bool:
    """Detect providers/gateways that reject OpenAI response_format."""
    text = str(exc or "").casefold()
    needles = (
        "response_format",
        "response format",
        "json_object",
        "json mode",
        "unsupported parameter",
        "unknown parameter",
        "not supported",
    )
    return any(needle in text for needle in needles)


RETIRED_PROTOCOL_MESSAGE = "这个技能使用的模型协议已停止支持。请把供应商改成 OpenAI 协议后再试。"

_OPENAI_ROLES = {
    "human": "user",
    "user": "user",
    "ai": "assistant",
    "assistant": "assistant",
    "AIMessageChunk": "assistant",
    "system": "system",
    "tool": "tool",
}


class RetiredProtocolError(RuntimeError):
    """已保存的 Anthropic 协议。不创建客户端，也不改走 OpenAI。"""


def _openai_messages(messages: list) -> list[dict[str, Any]]:
    converted = []
    for msg in messages or []:
        if isinstance(msg, dict):
            converted.append(msg)
            continue
        role = _OPENAI_ROLES.get(str(getattr(msg, "type", "") or ""), "user")
        content = getattr(msg, "content", "")
        if content is None:
            content = ""
        converted.append({"role": role, "content": content})
    return converted


def _reject_retired_protocol(request: BasicLLMRequest) -> None:
    if getattr(request, "protocol_type", "") == "anthropic":
        raise RetiredProtocolError(RETIRED_PROTOCOL_MESSAGE)


class OpenAIChatClient:
    """OpenAI 兼容聊天客户端。invoke 与 astream 都走官方 SDK。"""

    def __init__(self, request: BasicLLMRequest, *, disable_stream: bool, timeout: float, max_retries: int | None) -> None:
        self.request = request
        self.model = request.model
        self.model_name = request.model
        self.temperature = _request_temperature(request)
        self.disable_stream = disable_stream
        self.timeout = timeout
        self.max_retries = max_retries
        self.callbacks = object()
        self.openai_api_key = request.openai_api_key
        self.openai_api_base = request.openai_api_base
        show_think = bool((request.extra_config or {}).get("show_think", False))
        self.extra_body = dict(_build_openai_thinking_extra_body(request.model, show_think))
        if request.openai_api_base:
            SSRFValidator.validate_llm_endpoint(request.openai_api_base)

    def _sdk_kwargs(self) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "api_key": self.request.openai_api_key,
            "timeout": self.timeout,
            "default_headers": openai_compat_sdk_headers(),
            **sdk_http_options(self.request.skip_ssl_verify),
        }
        if self.max_retries is not None:
            kwargs["max_retries"] = self.max_retries
        if self.request.openai_api_base:
            kwargs["base_url"] = self.request.openai_api_base
        return kwargs

    def _call_kwargs(self, messages: list) -> dict[str, Any]:
        call: dict[str, Any] = {
            "model": self.request.model,
            "messages": _openai_messages(messages),
        }
        if self.temperature is not None:
            call["temperature"] = self.temperature
        if self.request.max_output_tokens and self.request.max_output_tokens > 0:
            call["max_tokens"] = self.request.max_output_tokens
        if self.extra_body:
            call["extra_body"] = self.extra_body
        return call

    def invoke(self, messages, config=None, **kwargs):
        response = OpenAI(**self._sdk_kwargs()).chat.completions.create(**self._call_kwargs(messages))
        choice = response.choices[0]
        message = choice.message
        text = _normalize_message_content(getattr(message, "content", None))
        usage = _isolated_usage_dict(getattr(response, "usage", None))
        return ChatMessage(
            text,
            role="ai",
            response_metadata={
                "finish_reason": str(getattr(choice, "finish_reason", "") or ""),
                "token_usage": {
                    "input_tokens": usage.get("prompt_tokens", 0),
                    "output_tokens": usage.get("completion_tokens", 0),
                    "prompt_tokens": usage.get("prompt_tokens", 0),
                    "completion_tokens": usage.get("completion_tokens", 0),
                },
            },
        )

    async def astream(self, messages, config=None, **kwargs):
        stream = await AsyncOpenAI(**self._sdk_kwargs()).chat.completions.create(**self._call_kwargs(messages), stream=True)
        async for chunk in stream:
            choices = getattr(chunk, "choices", None) or []
            if not choices:
                continue
            choice = choices[0]
            delta = getattr(choice, "delta", None)
            content = getattr(delta, "content", None) if delta is not None else None
            text = _normalize_message_content(content) if content else ""
            metadata = {}
            reason = getattr(choice, "finish_reason", None)
            if reason:
                metadata["finish_reason"] = str(reason)
            if text or metadata:
                yield ChatMessage(text, role="ai", response_metadata=metadata)


class LLMClientFactory:
    """LLM客户端工厂"""

    @staticmethod
    def _resolve_timeout(request: BasicLLMRequest = None, timeout=None, default: float = 300.0) -> float:
        """解析 LLM 客户端超时，允许请求级 extra_config 覆盖全局环境变量。"""
        if timeout is not None:
            raw_timeout = timeout
        else:
            extra_config = request.extra_config if request and request.extra_config else {}
            raw_timeout = os.getenv("LLM_INVOKE_TIMEOUT", "300")
            for config_key in ("timeout", "request_timeout", "llm_timeout"):
                configured_timeout = extra_config.get(config_key)
                if configured_timeout is not None:
                    raw_timeout = configured_timeout
                    break
        try:
            resolved_timeout = float(raw_timeout)
        except (TypeError, ValueError):
            resolved_timeout = default
        return max(resolved_timeout, 1.0)

    @staticmethod
    def create_client(request: BasicLLMRequest, disable_stream=False, isolated=False, timeout=None, max_retries=None) -> OpenAIChatClient:
        """创建 OpenAI 兼容客户端。Anthropic 协议直接拒绝，不改走 OpenAI。"""
        _reject_retired_protocol(request)
        llm = LLMClientFactory._create_openai_client(request, disable_stream, timeout, max_retries=max_retries)
        if isolated:
            llm.callbacks = None
        return llm

    @staticmethod
    def _create_openai_client(
        request: BasicLLMRequest, disable_stream: bool, timeout: int = None, max_retries: int | None = None
    ) -> OpenAIChatClient:
        """创建 OpenAI 兼容客户端。"""
        return OpenAIChatClient(
            request,
            disable_stream=disable_stream,
            timeout=LLMClientFactory._resolve_timeout(request, timeout=timeout),
            max_retries=max_retries,
        )

    @staticmethod
    def create_isolated_client(request: BasicLLMRequest) -> OpenAI:
        """创建独立的 OpenAI 客户端。Anthropic 协议直接拒绝。"""
        _reject_retired_protocol(request)
        return LLMClientFactory._create_isolated_openai_client(request)

    @staticmethod
    def _create_isolated_openai_client(request: BasicLLMRequest) -> OpenAI:
        """创建独立的原生 OpenAI 客户端"""
        kwargs = {
            "api_key": request.openai_api_key,
            "timeout": LLMClientFactory._resolve_timeout(request),
            "default_headers": openai_compat_sdk_headers(),
        }
        if request.openai_api_base:
            # SSRF 防护：验证 API base URL（宽松模式，允许内网 LLM 服务）
            SSRFValidator.validate_llm_endpoint(request.openai_api_base)
            kwargs["base_url"] = request.openai_api_base
        return OpenAI(**kwargs, **sdk_http_options(request.skip_ssl_verify))

    @staticmethod
    def invoke_isolated(request: BasicLLMRequest, messages: list) -> str:
        """使用独立 OpenAI 客户端调用。Anthropic 协议直接拒绝。"""
        _reject_retired_protocol(request)
        return LLMClientFactory._invoke_isolated_openai(request, messages)

    @staticmethod
    def _invoke_isolated_openai(request: BasicLLMRequest, messages: list) -> str:
        """使用独立 OpenAI 客户端调用"""
        client = LLMClientFactory._create_isolated_openai_client(request)
        call_kwargs = {
            "model": request.model,
            "messages": _openai_messages(messages),
        }
        _apply_temperature(call_kwargs, request)
        if request.max_output_tokens > 0:
            call_kwargs["max_tokens"] = request.max_output_tokens

        response_format = (request.extra_config or {}).get("response_format")
        if response_format:
            call_kwargs["response_format"] = response_format

        # 隔离调用默认关闭 thinking，避免规划/结构化输出被 reasoning 占满输出额度
        thinking_body = _isolated_thinking_extra_body(request)
        if thinking_body:
            call_kwargs["extra_body"] = thinking_body

        # 直接调用原生 OpenAI API；部分网关不支持 response_format，自动降级重试
        try:
            response = client.chat.completions.create(**call_kwargs)
        except Exception as exc:
            if not response_format or not _is_unsupported_response_format_error(exc):
                raise
            call_kwargs.pop("response_format", None)
            response = client.chat.completions.create(**call_kwargs)
        usage = getattr(response, "usage", None)
        finish_reason = str(getattr(response.choices[0], "finish_reason", "") or "")
        message = response.choices[0].message
        text = _normalize_message_content(getattr(message, "content", None))
        if not text:
            refusal = getattr(message, "refusal", None)
            if refusal:
                text = _normalize_message_content(refusal)
                finish_reason = finish_reason or "refusal"
        _attach_isolated_openai_result(
            request,
            thinking_body=thinking_body,
            finish_reason=finish_reason,
            usage=usage,
            message=message,
            text=text,
        )
        return text

    @staticmethod
    def stream_isolated(request: BasicLLMRequest, messages: list):
        """Yield text deltas from an isolated OpenAI stream. Anthropic 协议直接拒绝。"""
        _reject_retired_protocol(request)
        yield from LLMClientFactory._stream_isolated_openai(request, messages)

    @staticmethod
    def _normalize_openai_messages(messages: list) -> list:
        return _openai_messages(messages)

    @staticmethod
    def _stream_isolated_openai(request: BasicLLMRequest, messages: list):
        client = LLMClientFactory._create_isolated_openai_client(request)
        openai_messages = LLMClientFactory._normalize_openai_messages(messages)
        call_kwargs = {
            "model": request.model,
            "messages": openai_messages,
            "stream": True,
        }
        _apply_temperature(call_kwargs, request)
        if request.max_output_tokens > 0:
            call_kwargs["max_tokens"] = request.max_output_tokens

        response_format = (request.extra_config or {}).get("response_format")
        if response_format:
            call_kwargs["response_format"] = response_format

        thinking_body = _isolated_thinking_extra_body(request)
        if thinking_body:
            call_kwargs["extra_body"] = thinking_body

        try:
            stream = client.chat.completions.create(**call_kwargs)
        except Exception as exc:
            if not response_format or not _is_unsupported_response_format_error(exc):
                raise
            call_kwargs.pop("response_format", None)
            stream = client.chat.completions.create(**call_kwargs)

        finish_reason = ""
        usage = None
        for chunk in stream:
            if getattr(chunk, "usage", None) is not None:
                usage = chunk.usage
            choices = getattr(chunk, "choices", None) or []
            if not choices:
                continue
            choice = choices[0]
            reason = getattr(choice, "finish_reason", None)
            if reason:
                finish_reason = str(reason)
            delta = getattr(choice, "delta", None)
            content = getattr(delta, "content", None) if delta is not None else None
            text = _normalize_message_content(content) if content else ""
            if text:
                yield text

        request.extra_config = {
            **(request.extra_config or {}),
            "_isolated_finish_reason": finish_reason,
            "_isolated_output_truncated": finish_reason.casefold() in {"length", "max_tokens", "max_output_tokens", "token_limit"},
        }
        if usage is not None:
            request.extra_config = {
                **(request.extra_config or {}),
                "_isolated_usage": {
                    "prompt_tokens": int(getattr(usage, "prompt_tokens", 0) or 0),
                    "completion_tokens": int(getattr(usage, "completion_tokens", 0) or 0),
                },
            }
