"""技能对话的 Codex 一轮。

每个请求一个进程、一份临时家目录。已保存的 Anthropic 供应商或协议不启动进程。
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import shutil
import socket
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

from ag_ui.core import (
    CustomEvent,
    EventType,
    RunErrorEvent,
    RunFinishedEvent,
    RunStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
    ToolCallArgsEvent,
    ToolCallEndEvent,
    ToolCallResultEvent,
    ToolCallStartEvent,
)
from ag_ui.encoder import EventEncoder

from apps.core.logger import opspilot_logger as logger
from apps.opspilot.metis.llm.agent.tool_execution_planner import operation_prompt_hints, requests_target_command, target_job_tools
from apps.opspilot.metis.llm.chain.entity import BasicLLMRequest, BasicLLMResponse, ExtraConfig
from apps.opspilot.metis.llm.chain.nested_stream import OwnedStreamContext, attach_owned_stream_context
from apps.opspilot.metis.llm.chain.prepare_llm_context import LLMContextWindowExceeded, prepare_messages_for_llm
from apps.opspilot.metis.llm.common.chat_message import ChatMessage, ToolMessage, message_role
from apps.opspilot.metis.llm.common.empty_result import EMPTY_RESULT_RULE
from apps.opspilot.metis.llm.common.llm_error_diagnostics import classify_llm_error, exception_content, provider_error_message
from apps.opspilot.metis.llm.common.token_usage import TokenUsageAccumulator
from apps.opspilot.metis.llm.tools.date.current_time import get_current_time
from apps.opspilot.metis.llm.tools.resident_builtins import (
    _ATTACHMENT_CHITCHAT_RE,
    _asks_current_clock,
    collect_generated_attachment_filenames,
    looks_like_attachment_file_task,
)
from apps.opspilot.services.conversation_skill_package import PREPARE_CONVERSATION_SKILL_PACKAGE_TOOL, _requests_skill_package
from apps.opspilot.services.job_tool_service import job_confirmation_decision
from apps.opspilot.services.ppt_master_runtime import (
    apply_ppt_continuation_packages,
    begin_ppt_run,
    current_ppt_run,
    discard_ppt_run,
    execution_guidance,
    link_workspace,
    ppt_pages_missing_reason,
    ppt_probe_reason,
    settle_ppt_export,
    turn_uses_ppt,
    workspace_has_svg_pages,
)
from apps.opspilot.services.skill_channel_tool_organization import OrganizationChoiceRequired
from apps.opspilot.utils.execution_interrupt import is_interrupt_requested_async
from apps.opspilot.utils.pending_question import KIND_K8S_REPAIR_MODE, allows_user_questions, save_pending_question
from apps.opspilot.utils.stream_common import process_think_buffer

SKILL_SANDBOX_TOOL_ORDER = (
    "read_file",
    "write_file",
    "edit_file",
    "ls",
    "glob",
    "glob_search",
    "grep",
    "grep_search",
    "execute",
)
SKILL_FS_TOOLS = frozenset(SKILL_SANDBOX_TOOL_ORDER)
ATTACHMENT_MISSING_MESSAGE = "智能体未能生成计划中的附件"
SKILL_PACKAGE_MISSING_MESSAGE = "还没有发出技能包确认卡，技能包没有写入。"
STALE_CHOICE_MESSAGE = "这次选择无效。请刷新会话并回答最新的卡片。如果卡片已过期，请重新发起请求。"
JOB_CANCELLED_MESSAGE = "已取消本次脚本执行。"
JOB_TARGET_CANCELLED_MESSAGE = "已取消选择作业目标，没有提交作业。"
JOB_TOOL_MISSING_MESSAGE = "当前没有使用作业执行工具的权限。"
NO_TARGET_JOB_MESSAGE = "本轮没有可执行该目标节点操作的授权作业计划，未提交作业。"
JOB_SCRIPT_MISSING_MESSAGE = "无法恢复这张卡上的脚本和目标，请重新生成确认卡。"
UNATTENDED_NOTE = "本次没有用户在线。需要确认的工具已跳过，对应步骤不会执行。"
K8S_REPAIR_QUESTION = "请选择修复展示方式"
_PPT_USER_NOTICES = {
    "exported": "PPT 已导出，可以下载。",
    "compile_failed": "页面已经写好，但导出没有生成 pptx。",
    "pages_missing": "页面 SVG 没有写出来，所以没有导出 pptx。",
}
UNSUPPORTED_PROTOCOL_MESSAGE = "这个技能使用的模型协议已停止支持。请把供应商改成 OpenAI 协议后再试。"
CONTEXT_WINDOW_MESSAGE = "当前模型上下文窗口不足，无法完成本次带工具的诊断。请换用更大上下文的模型，或减少启用的工具类别后再试。"
SECRET_REDACTION_LINE = "不要在回复或工具参数里泄露密钥、令牌或凭证。"
TOOL_RESULT_LINE = "这条适用于每一个工具。" + EMPTY_RESULT_RULE
INTERRUPTED_MESSAGE = "执行已中断"
LOCAL_EXECUTION_TOOLS = frozenset({"shell_execute", "python_execute_direct", "execute"})
LOCAL_EXECUTION_REFUSAL = "这次已经是目标机器操作。Shell、Python 和技能执行不会执行。"
LOOKUP_REQUIRED_MESSAGE = "本步未取得资源查询结果，无法确认有哪些资源可用。"
PROVIDER_NAME = "opspilot"
API_KEY_ENV = "OPSPLOT_CODEX_API_KEY"

ToolExecutor = Callable[[dict[str, Any]], str]
SessionRunner = Callable[["PreparedCodexTurn", dict[str, ToolExecutor]], Awaitable["CodexTurnOutcome"]]


class CodexSkillRequest(BasicLLMRequest):
    pass


@dataclass
class CodexPlanStep:
    step_index: int
    title: str


@dataclass
class CodexToolCall:
    call_id: str
    name: str
    arguments: dict[str, Any]
    result: str


@dataclass
class CodexTurnOutcome:
    text: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    plan_steps: list[CodexPlanStep] = field(default_factory=list)
    tool_calls: list[CodexToolCall] = field(default_factory=list)
    error: str | None = None
    interrupted: bool = False
    choice_request: dict[str, Any] | None = None
    counted: bool = False
    browser_steps: list[str] = field(default_factory=list)
    browser_events: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    owned_events: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    job_results: list[Any] = field(default_factory=list)


class CodexTurnInterrupted(Exception):
    """本轮中断标记已经置上，进程应退出。"""


class CodexTurnWaiting(Exception):
    """确认卡已经写下，这一轮应退出，下一句再开进程。"""

    def __init__(self, text: str, choice: dict[str, Any] | None = None) -> None:
        self.text = text
        self.choice = choice
        super().__init__(text)


@dataclass
class PreparedCodexTurn:
    model: str
    api_base: str
    api_key: str
    developer_instructions: str
    user_text: str
    images: list[str]
    dynamic_tools: list[dict[str, Any]]
    home_dir: str
    cwd: str
    thread_config: dict[str, Any]
    execution_id: str = ""
    tool_gate: TurnToolGate | None = None
    interrupt_checker: Callable[[str], Awaitable[bool]] | None = None
    live_text: asyncio.Queue | None = None
    live_loop: asyncio.AbstractEventLoop | None = None


def uses_retired_anthropic(chat_kwargs: dict | None) -> bool:
    payload = chat_kwargs or {}
    protocol = str(payload.get("protocol_type") or "")
    vendor = str(payload.get("vendor_type") or "")
    return protocol == "anthropic" or vendor == "anthropic"


def retired_skill_message(llm_model) -> str | None:
    """已保存的 Anthropic 记录不进入格式化，也就不会发起模型调用。"""
    vendor = getattr(llm_model, "vendor", None)
    vendor_type = ""
    if getattr(llm_model, "vendor_id", None):
        vendor_type = str(getattr(vendor, "vendor_type", "") or "")
    protocol = str(getattr(llm_model, "protocol_type", "") or "")
    if uses_retired_anthropic({"protocol_type": protocol, "vendor_type": vendor_type}):
        return UNSUPPORTED_PROTOCOL_MESSAGE
    return None


def _timeout_message(request: BasicLLMRequest, seconds: int) -> str:
    # 文案表只在超时时读取。
    from apps.core.utils.loader import LanguageLoader

    locale = str(getattr(request, "locale", "") or "").strip() or "en"
    loader = LanguageLoader(app="opspilot", default_lang=locale)
    template = loader.get("error.llm_timeout") or "Agent execution timed out (>{seconds}s). Please try again later."
    try:
        return str(template).format(seconds=seconds)
    except (KeyError, ValueError):
        return str(template)


def turn_timeout_seconds() -> int:
    raw = os.getenv("AGENT_EXECUTE_TIMEOUT") or os.getenv("LLM_INVOKE_TIMEOUT") or "300"
    try:
        return max(int(raw), 1)
    except (TypeError, ValueError):
        return 300


def codex_home_root() -> Path:
    return Path(os.getenv("OPSPILOT_CODEX_HOME_ROOT") or Path(os.getenv("TEMP") or "/tmp") / "opspilot-codex-turns")


def sweep_codex_homes_on_process_start() -> None:
    """上一轮进程被杀掉时家目录还在。这次进程起来清掉已经超过整轮超时的。"""
    try:
        sweep_stale_codex_homes(codex_home_root(), older_than_seconds=turn_timeout_seconds())
    except Exception as exc:
        logger.warning(
            "event=codex_home_sweep_failed failed_stage=startup error_type=%s",
            type(exc).__name__,
        )


def sweep_stale_codex_homes(root: Path, *, older_than_seconds: int) -> None:
    if not root.exists():
        return
    cutoff = time.time() - older_than_seconds
    for child in root.iterdir():
        if not child.is_dir():
            continue
        try:
            if child.stat().st_mtime <= cutoff:
                shutil.rmtree(child, ignore_errors=True)
        except OSError:
            logger.warning("event=codex_home_sweep_failed failed_stage=sweep error_type=OSError")


def _log_token(value: Any, limit: int = 120) -> str:
    text = str(value or "").replace("\r", " ").replace("\n", " ")
    return text[:limit]


def _log_tool_names(specs: list[dict[str, Any]]) -> str:
    return _log_token(",".join(str(spec.get("name") or "") for spec in specs), 200)


def _toml_string(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


# 0.177.4 对未知模型仍公布 exec_command。这些开关按实测从请求里拿掉 Shell 和其余自带工具。
# 模型列表拉取在 features 里。顶层旧键和 feedback 这份二进制不认识。
_CLOSED_CODEX_FEATURES = (
    "api_key_model_discovery",
    "shell_tool",
    "unified_exec",
    "unified_exec_tty",
    "shell_snapshot",
    "view_image",
    "goals",
    "image_generation",
    "plugins",
    "apps",
    "computer_use",
    "browser_use",
)


def write_turn_config(home: Path, *, model: str, api_base: str) -> dict[str, Any]:
    provider = {
        "name": PROVIDER_NAME,
        "base_url": api_base,
        "env_key": API_KEY_ENV,
        "wire_api": "responses",
    }
    features = {name: False for name in _CLOSED_CODEX_FEATURES}
    thread_config = {
        "model": model,
        "model_provider": PROVIDER_NAME,
        "model_reasoning_summary": "none",
        "web_search": "disabled",
        "sandbox_mode": "read-only",
        "check_for_update_on_startup": False,
        "analytics": {"enabled": False},
        "otel": {"metrics_exporter": "none"},
        "features": features,
        "agents": {"enabled": False},
        "model_providers": {PROVIDER_NAME: provider},
    }
    lines = [
        "check_for_update_on_startup = false",
        'web_search = "disabled"',
        'sandbox_mode = "read-only"',
        'model_reasoning_summary = "none"',
        f"model = {_toml_string(model)}",
        f'model_provider = "{PROVIDER_NAME}"',
        "",
        "[analytics]",
        "enabled = false",
        "",
        "[otel]",
        'metrics_exporter = "none"',
        "",
        "[features]",
        *[f"{name} = false" for name in _CLOSED_CODEX_FEATURES],
        "",
        "[agents]",
        "enabled = false",
        "",
        f"[model_providers.{PROVIDER_NAME}]",
        f'name = "{PROVIDER_NAME}"',
        f"base_url = {_toml_string(api_base)}",
        f'env_key = "{API_KEY_ENV}"',
        'wire_api = "responses"',
        "",
    ]
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_text("\n".join(lines), encoding="utf-8")
    return thread_config


def visible_answer(text: str) -> str:
    output, rest, in_think = process_think_buffer(text or "", False)
    if not in_think:
        output += rest
    return output.strip()


_THINK_OPEN = "<think>"
_THINK_CLOSE = "</think>"


def _tag_hold(text: str, tag: str) -> int:
    limit = min(len(tag) - 1, len(text))
    for size in range(limit, 0, -1):
        if tag.startswith(text[-size:]):
            return size
    return 0


class LiveAnswer:
    """把模型增量里的思考标记去掉，再交给正在打开的回答。"""

    def __init__(self, queue: asyncio.Queue) -> None:
        self.queue = queue
        self.pending = ""
        self.in_think = False

    def push(self, delta: str) -> None:
        if not delta:
            return
        self.pending += delta
        visible: list[str] = []
        while self.pending:
            if self.in_think:
                end = self.pending.find(_THINK_CLOSE)
                if end < 0:
                    hold = _tag_hold(self.pending, _THINK_CLOSE)
                    self.pending = self.pending[-hold:] if hold else ""
                    break
                self.pending = self.pending[end + len(_THINK_CLOSE) :]
                self.in_think = False
                continue
            start = self.pending.find(_THINK_OPEN)
            if start < 0:
                hold = _tag_hold(self.pending, _THINK_OPEN)
                emit = self.pending[:-hold] if hold else self.pending
                if emit:
                    visible.append(emit)
                self.pending = self.pending[-hold:] if hold else ""
                break
            if start:
                visible.append(self.pending[:start])
            self.pending = self.pending[start + len(_THINK_OPEN) :]
            self.in_think = True
        text = "".join(visible)
        if text:
            self.queue.put_nowait(text)

    def flush(self) -> None:
        if not self.in_think and self.pending and _tag_hold(self.pending, _THINK_OPEN) != len(self.pending):
            self.queue.put_nowait(self.pending)
        self.pending = ""
        self.in_think = False


def _unsent_visible(sent: str, final: str) -> str:
    if not sent:
        return final
    if final.startswith(sent):
        return final[len(sent) :]
    return final


@dataclass(frozen=True)
class LivePlanUpdate:
    titles: tuple[str, ...]


@dataclass(frozen=True)
class LiveToolCall:
    call: CodexToolCall


def publish_live(turn: PreparedCodexTurn, item: Any) -> None:
    """读线程和事件循环共用这一条队列。跨线程必须回到循环上再写入。"""
    queue = turn.live_text
    if queue is None:
        return
    loop = turn.live_loop
    try:
        current = asyncio.get_running_loop()
    except RuntimeError:
        current = None
    if loop is None or current is loop:
        queue.put_nowait(item)
        return
    loop.call_soon_threadsafe(queue.put_nowait, item)


def _codex_status_message(text: str) -> str:
    """0.177.4 把供应商 message 包进状态码，并在末尾附上请求地址。"""
    collapsed = " ".join(text.split())
    if not collapsed.startswith("unexpected status "):
        return ""
    head, separator, url = collapsed.rpartition(", url: ")
    if not separator or not url.startswith(("http://", "https://")):
        return ""
    cut = head.find(": ")
    message = head[cut + 2 :].strip() if cut >= 0 else ""
    # 没有内层 message 时仍去掉请求地址，只留状态行。
    return (message or head.strip())[:500]


def user_facing_provider_error(exc: BaseException) -> str:
    raw = str(exc)
    message = provider_error_message(raw) or _codex_status_message(raw)
    if message:
        return message
    return exception_content(exc)


def _prior_attachment_filenames(request: BasicLLMRequest) -> list[str]:
    """可见助手正文里已经生成过的文件名。下一轮改文件时用它递增版本。"""
    messages = []
    for item in request.chat_history or []:
        if isinstance(item, dict):
            event = str(item.get("event") or "")
            message = str(item.get("message") or "")
        else:
            event = str(getattr(item, "event", "") or "")
            message = str(getattr(item, "message", "") or "")
        if event in {"bot", "assistant"}:
            messages.append({"role": "assistant", "content": message})
    return collect_generated_attachment_filenames(messages)


_TOOL_CALL_GROUP_MARK = '<div class="tool-call-group'
_DIV_TAG_RE = re.compile(r"</?div\b[^>]*>", re.IGNORECASE)


def _strip_tool_call_groups(text: str) -> str:
    """页面把工具卡片画进助手正文。下一轮只留卡片外面的句子。"""
    if _TOOL_CALL_GROUP_MARK not in text:
        return text
    pieces: list[str] = []
    index = 0
    while index < len(text):
        start = text.find(_TOOL_CALL_GROUP_MARK, index)
        if start < 0:
            pieces.append(text[index:])
            break
        pieces.append(text[index:start])
        end = _end_of_div(text, start)
        if end < 0:
            pieces.append(text[start:])
            break
        index = end
    return "".join(pieces).strip()


def _end_of_div(text: str, start: int) -> int:
    depth = 0
    for match in _DIV_TAG_RE.finditer(text, start):
        depth += -1 if match.group(0).lower().startswith("</") else 1
        if depth == 0:
            return match.end()
    return -1


def _assistant_history_text(message: str) -> str:
    """助手历史只留可见正文。事件数组里的工具参数不进下一轮。"""
    if message.strip().startswith("["):
        # 渠道模块顶层导入 agui_chat，agui_chat 再导入本模块。调用时导入避开这个环。
        from apps.opspilot.services.skill_channel_chat_service import visible_assistant_text

        message = visible_assistant_text(message)
    return _strip_tool_call_groups(visible_answer(message))


def _history_item_text(item: Any) -> tuple[str, str]:
    if isinstance(item, dict):
        event = str(item.get("event") or "")
        message = str(item.get("message") or "")
    else:
        event = str(getattr(item, "event", "") or "")
        message = str(getattr(item, "message", "") or "")
    if event in {"bot", "assistant"}:
        message = _assistant_history_text(message)
    else:
        message = visible_answer(message)
    return event, message


def _history_messages(request: BasicLLMRequest) -> list[Any]:
    """系统提示、更早的可见正文和本轮用户原文分开，本地裁剪才能丢掉更早轮次。"""
    messages: list[Any] = []
    if request.system_message_prompt:
        messages.append(ChatMessage(str(request.system_message_prompt), role="system"))
    for item in request.chat_history or []:
        event, message = _history_item_text(item)
        if not message:
            continue
        if event == "user":
            messages.append(ChatMessage(message, role="human"))
        elif event in {"bot", "assistant"}:
            messages.append(ChatMessage(message, role="ai"))
    current = visible_answer(str(request.user_message or ""))
    if current and not (messages and message_role(messages[-1]) == "human" and messages[-1].content == current):
        messages.append(ChatMessage(current, role="human"))
    elif not any(message_role(message) == "human" for message in messages):
        messages.append(ChatMessage(current, role="human"))
    return messages


def _user_text_from_messages(messages: list[Any]) -> str:
    lines: list[str] = []
    for message in messages:
        if message_role(message) == "human":
            role = "用户"
        elif message_role(message) == "ai":
            role = "助手"
        else:
            continue
        content = message.content if isinstance(message.content, str) else str(message.content or "")
        text = visible_answer(content)
        if text:
            lines.append(f"{role}: {text}")
    return "\n".join(lines)


def _current_images(request: BasicLLMRequest) -> list[str]:
    extra = ExtraConfig.from_raw(request.extra_config)
    raw = dict(request.extra_config or {})
    if raw.get("is_multimodal") is False:
        return []
    images = []
    for url in extra.current_image_data or []:
        text = str(url or "")
        if text.startswith("data:image/"):
            images.append(text)
    return images


def _tool_schema(tool: Any) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "object", "properties": {}}
    args_schema = getattr(tool, "args_schema", None)
    if args_schema is not None and hasattr(args_schema, "model_json_schema"):
        schema = args_schema.model_json_schema()
    elif isinstance(getattr(tool, "args", None), dict) and tool.args:
        schema = {"type": "object", "properties": tool.args}
    name = str(getattr(tool, "name", "") or "")
    description = str(getattr(tool, "description", "") or name)
    return {
        "type": "function",
        "name": name,
        "description": description,
        "inputSchema": schema,
    }


class TurnToolGate:
    """一轮里后到的本机执行和未查询的动作，在工具结果里拒绝。"""

    def __init__(self, tools: list[Any], *, target_marked: bool) -> None:
        self._tools = {str(getattr(tool, "name", "") or ""): tool for tool in tools}
        self.target_marked = target_marked
        self.job_called = False
        self.produced: set[str] = set()

    def note_plan(self, text: str) -> None:
        if requests_target_command(str(text or "")):
            self.target_marked = True

    def refusal(self, name: str) -> str | None:
        if name in LOCAL_EXECUTION_TOOLS and (self.target_marked or self.job_called):
            return LOCAL_EXECUTION_REFUSAL
        meta = getattr(self._tools.get(name), "metadata", None) or {}
        if meta.get("lookup_before_action"):
            needed = meta.get("consumes_resource")
            if isinstance(needed, str) and needed and needed not in self.produced:
                return LOOKUP_REQUIRED_MESSAGE
        return None

    def note_result(self, name: str) -> None:
        meta = getattr(self._tools.get(name), "metadata", None) or {}
        produced = meta.get("produces_resource")
        if meta.get("readOnlyHint") is True and isinstance(produced, str) and produced:
            self.produced.add(produced)
        if name.startswith("job_mgmt_"):
            self.job_called = True


class PlanObserver:
    """计划通知在读线程里先记下，下一次工具请求才看得到。"""

    def __init__(
        self,
        gate: TurnToolGate | None,
        sink: list[str] | None = None,
        on_plan: Callable[[list[str]], None] | None = None,
    ) -> None:
        self._gate = gate
        self._sink = sink
        self._on_plan = on_plan
        self._parts: dict[str, str] = {}

    def observe(self, notification: Any) -> None:
        updated, steps = _turn_plan_update(notification)
        if updated:
            if self._sink is not None:
                self._sink[:] = steps
            if self._on_plan is not None and steps:
                self._on_plan(list(steps))
            if self._gate is not None and steps:
                self._gate.note_plan("\n".join(steps))
            return
        if self._gate is None:
            return
        text = _plan_text(notification, self._parts)
        if text:
            self._gate.note_plan(text)


def _payload_value(payload: Any, name: str, alias: str) -> Any:
    if isinstance(payload, dict):
        if name in payload:
            return payload[name]
        return payload.get(alias)
    if hasattr(payload, name):
        return getattr(payload, name)
    return getattr(payload, alias, None)


def _turn_plan_update(notification: Any) -> tuple[bool, list[str]]:
    """0.177.4 的计划更新不进回合结果。后一次通知整份替换。"""
    method = str(getattr(notification, "method", "") or "")
    payload = getattr(notification, "payload", None)
    if payload is None and isinstance(notification, dict):
        method = str(notification.get("method") or method)
        payload = notification.get("payload")
    if method != "turn/plan/updated":
        return False, []
    plan = _payload_value(payload, "plan", "plan")
    if not isinstance(plan, list):
        return True, []
    titles = []
    for step in plan:
        title = str(_payload_value(step, "step", "step") or "").strip()
        if title:
            titles.append(title)
    return True, titles


def _apply_observed_plan(outcome: CodexTurnOutcome, observed: list[str]) -> CodexTurnOutcome:
    if outcome.plan_steps or not observed:
        return outcome
    outcome.plan_steps = [CodexPlanStep(step_index=index, title=title) for index, title in enumerate(observed)]
    return outcome


def _plan_text(notification: Any, parts: dict[str, str]) -> str:
    method = str(getattr(notification, "method", "") or "")
    payload = getattr(notification, "payload", None)
    if payload is None and isinstance(notification, dict):
        method = str(notification.get("method") or method)
        payload = notification.get("payload")
    if method == "item/plan/delta":
        item_id = str(_payload_value(payload, "item_id", "itemId") or "")
        delta = str(_payload_value(payload, "delta", "delta") or "")
        parts[item_id] = parts.get(item_id, "") + delta
        return parts[item_id]
    if method not in {"item/started", "item/completed"}:
        return ""
    item = _payload_value(payload, "item", "item")
    item_type = str(_payload_value(item, "type", "type") or "")
    if item_type != "plan":
        return ""
    return str(_payload_value(item, "text", "text") or "")


def _bind_plan_observer(
    client: Any,
    gate: TurnToolGate | None,
    sink: list[str] | None = None,
    on_plan: Callable[[list[str]], None] | None = None,
):
    router = getattr(client, "_router", None)
    if router is None or not hasattr(router, "route_notification") or (gate is None and sink is None and on_plan is None):
        return lambda: None
    observer = PlanObserver(gate, sink, on_plan)
    original = router.route_notification

    def route(notification: Any):
        observer.observe(notification)
        return original(notification)

    router.route_notification = route

    def restore() -> None:
        if router.route_notification is route:
            router.route_notification = original

    return restore


def _has_job_execution_tool(tools: list[Any]) -> bool:
    names = {str(getattr(tool, "name", "") or "") for tool in tools}
    return "openapi_http" in names or any(name.startswith("job_mgmt_") for name in names)


def _browser_step_event_value(info: dict[str, Any]) -> dict[str, Any]:
    return {
        "step_number": info.get("step_number", 0),
        "max_steps": info.get("max_steps", 0),
        "url": info.get("url", ""),
        "title": info.get("title", ""),
        "thinking": info.get("thinking"),
        "evaluation": info.get("evaluation"),
        "memory": info.get("memory"),
        "next_goal": info.get("next_goal"),
        "actions": info.get("actions", []),
        "screenshot": info.get("screenshot"),
    }


def _owned_custom_pair(event: Any) -> tuple[str, dict[str, Any]] | None:
    if not isinstance(event, dict) or event.get("event") != "on_custom_event":
        return None
    name = str(event.get("name") or "")
    data = event.get("data")
    if not name or name == "user_choice_request" or not isinstance(data, dict):
        return None
    return name, data


def _drain_owned_events(sandbox: TurnSandbox) -> list[tuple[str, dict[str, Any]]]:
    while not sandbox.choice_queue.empty():
        pair = _owned_custom_pair(sandbox.choice_queue.get_nowait())
        if pair is not None:
            sandbox.owned_events.append(pair)
    return list(sandbox.owned_events)


def _with_browser(outcome: CodexTurnOutcome, sandbox: TurnSandbox) -> CodexTurnOutcome:
    outcome.browser_steps = sandbox.browser_step_lines()
    outcome.browser_events = list(sandbox.browser_events)
    outcome.owned_events = _drain_owned_events(sandbox)
    outcome.job_results = list(sandbox.job_results)
    return outcome


class TurnSandbox:
    """业务工具沿用现有沙箱。第一次真正执行时才建工作区。"""

    def __init__(self, request: BasicLLMRequest) -> None:
        self._request = request
        self.sandbox = None
        self.ppt_run: Path | None = None
        self.choice_queue: asyncio.Queue = asyncio.Queue()
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None
        self.owned_events: list[tuple[str, dict[str, Any]]] = []
        self.job_results: list[Any] = []
        self._attachment_run_token = ""
        self._browser_step_lines: list[str] = []
        self._last_browser_evaluation = ""
        self.browser_events: list[tuple[str, dict[str, Any]]] = []

    def config(self) -> dict[str, Any]:
        if self.sandbox is None:
            from apps.opspilot.services.python_sandbox.attachments import ATTACHMENT_GRANT_KEY, resolve_attachment_grant
            from apps.opspilot.services.python_sandbox.runtime import PythonSandbox

            extra = self._request.extra_config or {}
            grant = extra.get(ATTACHMENT_GRANT_KEY) if isinstance(extra, dict) else None
            attachments = resolve_attachment_grant(grant) if grant else []
            self.sandbox = PythonSandbox(attachments=attachments)
            self._attachment_run_token = uuid.uuid4().hex
            if self.ppt_run is not None:
                link_workspace(Path(self.sandbox.workspace) / "ppt-workspace", self.ppt_run)
        extra = dict(self._request.extra_config or {}) if isinstance(self._request.extra_config, dict) else {}
        selected = _pending_payload(self._request).get("selected_job_target")
        payload = {
            "configurable": {
                **extra,
                "python_sandbox": self.sandbox,
                "graph_request": self._request,
                "caller_identity": extra.get("caller_identity"),
                "conversation_key": extra.get("conversation_key"),
                "skill_session_id": extra.get("skill_session_id"),
                "execution_id": str(extra.get("execution_id") or getattr(self._request, "thread_id", "") or ""),
                "thread_id": str(getattr(self._request, "thread_id", "") or extra.get("thread_id") or ""),
                "user_id": str(getattr(self._request, "user_id", "") or extra.get("user_id") or ""),
                "user_timezone": extra.get("user_timezone"),
                "locale": extra.get("locale") or getattr(self._request, "locale", None) or "en",
                "attachment_versioning": True,
                "attachment_run_token": self._attachment_run_token,
                "prior_attachment_filenames": _prior_attachment_filenames(self._request),
                "_selected_job_target": selected,
                "agui_owned_event_queue": self.choice_queue,
                "browser_step_callback": self._on_browser_step,
                "browser_custom_event_callback": self._on_browser_task,
            }
        }
        context = OwnedStreamContext(queue=self.choice_queue, loop=self._loop)
        return attach_owned_stream_context(payload, context)

    def _on_browser_step(self, step_info: dict[str, Any]) -> None:
        info = step_info if isinstance(step_info, dict) else {}
        next_goal = str(info.get("next_goal") or "")
        if next_goal:
            self._browser_step_lines.append(f"step{info.get('step_number', 0)} {next_goal}")
        evaluation = str(info.get("evaluation") or "")
        if evaluation:
            self._last_browser_evaluation = evaluation
        self.browser_events.append(("browser_step_progress", _browser_step_event_value(info)))

    def _on_browser_task(self, event_value: dict[str, Any]) -> None:
        self.browser_events.append(("browser_task_received", event_value if isinstance(event_value, dict) else {}))

    def browser_step_lines(self) -> list[str]:
        lines = list(self._browser_step_lines)
        if self._last_browser_evaluation:
            lines.append(f"最终结果: {self._last_browser_evaluation}")
        return lines

    def close(self) -> None:
        if self.sandbox is not None:
            self.sandbox.close()


def _is_mcp_tool(tool: Any) -> bool:
    return bool((getattr(tool, "metadata", None) or {}).get("opspilot_mcp"))


def _bind_executor(
    tool: Any,
    tool_name: str,
    gate: TurnToolGate,
    sandbox: TurnSandbox,
    publish: Callable[[Any], None] | None = None,
) -> ToolExecutor:
    def _publish(text: str, arguments: dict[str, Any], name: str = tool_name) -> None:
        if publish is None:
            return
        payload = arguments if isinstance(arguments, dict) else {"input": arguments}
        publish(LiveToolCall(CodexToolCall(call_id=uuid.uuid4().hex, name=name, arguments=payload, result=text)))

    def _invoke(arguments: dict[str, Any], bound=tool, name=tool_name) -> str:
        logger.debug("event=codex_tool_start name=%s", _log_token(name))
        refused = gate.refusal(name)
        if refused is not None:
            if name.startswith("job_mgmt_"):
                sandbox.job_results.append(None)
            _log_tool_done(name, refused, "refused")
            _publish(refused, arguments, name)
            return refused
        if name == "execute":
            ppt_reason = _ppt_execute_refusal(sandbox._request, arguments)
            if ppt_reason:
                _log_tool_done(name, ppt_reason, "blocked")
                _publish(ppt_reason, arguments, name)
                return ppt_reason
        try:
            if name == "request_user_choice":
                text = _request_user_choice(arguments, sandbox)
                _log_tool_done(name, text, "choice_rejected")
                _publish(text, arguments, name)
                return text
            if hasattr(bound, "invoke"):
                result = bound.invoke(arguments, config=sandbox.config())
            else:
                result = bound(arguments)
            _stop_for_tool_question(result, sandbox)
        except CodexTurnWaiting:
            logger.debug("event=codex_tool_done name=%s result_chars=%s outcome=%s", _log_token(name), 0, "choice")
            raise
        except OrganizationChoiceRequired:
            logger.debug("event=codex_tool_done name=%s result_chars=%s outcome=%s", _log_token(name), 0, "organization")
            raise
        except Exception as exc:
            text = exception_content(exc)
            _publish(text, arguments, name)
            raise
        gate.note_result(name)
        if name.startswith("job_mgmt_"):
            sandbox.job_results.append(result)
        text = _result_text(result)
        _log_tool_done(name, text, "ran")
        _publish(text, arguments, name)
        return text

    return _invoke


def _log_tool_done(name: str, text: str, outcome: str) -> None:
    logger.debug(
        "event=codex_tool_done name=%s result_chars=%s outcome=%s",
        _log_token(name),
        len(text or ""),
        outcome,
    )


def _result_text(result: Any) -> str:
    content = result.content if isinstance(result, ToolMessage) else result
    if isinstance(content, (dict, list)):
        return json.dumps(content, ensure_ascii=False, default=str)
    return str(content or "")


def _request_user_choice(arguments: dict[str, Any], sandbox: TurnSandbox) -> str:
    # 确认卡收口在现有中间件。顶层导入会把作业和集群守卫拉进每次工厂导入。
    from apps.opspilot.metis.llm.middleware.terminal_user_choice import finalize_user_choice, guard_rejection

    config = sandbox.config()
    call = {"name": "request_user_choice", "id": "choice", "args": arguments}
    rejection = guard_rejection(call, config.get("configurable") or {}, [])
    if rejection:
        return rejection
    question_text, tool_message = finalize_user_choice(
        question=str(arguments.get("question") or ""),
        question_type=str(arguments.get("question_type") or "single_select"),
        options=arguments.get("options") if isinstance(arguments.get("options"), list) else None,
        config=config,
        messages=[],
        tool_call_id="choice",
    )
    if getattr(tool_message, "status", None) == "error":
        return str(tool_message.content or "")
    raise CodexTurnWaiting(question_text, _take_choice_request(sandbox))


def _stop_for_tool_question(result: Any, sandbox: TurnSandbox) -> None:
    # 作业确认卡由工具结果带出。顶层导入会把同一套守卫拉进工厂。
    from apps.opspilot.metis.llm.common.tool_input import tool_input_request
    from apps.opspilot.metis.llm.middleware.terminal_user_choice import finalize_tool_question

    if not isinstance(result, ToolMessage) or tool_input_request(result) is None:
        return
    question = finalize_tool_question(messages=[result], config=sandbox.config())
    if question is None:
        return
    raise CodexTurnWaiting(str(question.content or ""), _take_choice_request(sandbox))


def _take_choice_request(sandbox: TurnSandbox) -> dict[str, Any] | None:
    payload = None
    while not sandbox.choice_queue.empty():
        event = sandbox.choice_queue.get_nowait()
        data = event.get("data") if isinstance(event, dict) else None
        if isinstance(event, dict) and event.get("name") == "user_choice_request" and isinstance(data, dict):
            payload = data
            continue
        pair = _owned_custom_pair(event)
        if pair is not None:
            sandbox.owned_events.append(pair)
    return payload


def _dedupe_tools(
    tools: list[Any],
    *,
    gate: TurnToolGate,
    sandbox: TurnSandbox,
    publish: Callable[[Any], None] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, ToolExecutor], list[Any]]:
    specs: list[dict[str, Any]] = []
    executors: dict[str, ToolExecutor] = {}
    kept: list[Any] = []
    mcp_flags: dict[str, bool] = {}
    for tool in tools:
        name = str(getattr(tool, "name", "") or "")
        if not name:
            continue
        incoming_mcp = _is_mcp_tool(tool)
        if name in executors:
            logger.warning("event=codex_tool_name_dropped failed_stage=tool_list error_type=duplicate name=%s", name)
            if mcp_flags[name] and not incoming_mcp:
                specs[:] = [spec for spec in specs if spec.get("name") != name]
                kept[:] = [item for item in kept if str(getattr(item, "name", "") or "") != name]
                specs.append(_tool_schema(tool))
                executors[name] = _bind_executor(tool, name, gate, sandbox, publish)
                kept.append(tool)
                mcp_flags[name] = False
            continue
        specs.append(_tool_schema(tool))
        executors[name] = _bind_executor(tool, name, gate, sandbox, publish)
        kept.append(tool)
        mcp_flags[name] = incoming_mcp
    gate._tools = {str(getattr(tool, "name", "") or ""): tool for tool in kept}
    return specs, executors, kept


def _ppt_execute_refusal(request: BasicLLMRequest, arguments: dict[str, Any]) -> str | None:
    run = current_ppt_run(request)
    if run is None or not isinstance(arguments, dict):
        return None
    command = str(arguments.get("command") or arguments.get("cmd") or "")
    if not command and isinstance(arguments.get("input"), str):
        command = arguments["input"]
    reason = ppt_probe_reason(command) or ppt_pages_missing_reason(command, has_pages=workspace_has_svg_pages(run))
    return reason or None


def select_turn_tools(tools: list[Any], request: BasicLLMRequest) -> list[Any]:
    """代码只做硬门槛。其余工具留给 Codex 选。"""
    if int(getattr(request, "max_model_calls", 0) or 0) == 1:
        return []
    user_message = str(request.user_message or "")
    extra = dict(request.extra_config or {})
    if requests_target_command(user_message):
        selected = target_job_tools(tools)
    else:
        packages = list(extra.get("matched_skill_packages") or []) or list(extra.get("enabled_skill_packages") or [])
        chitchat = bool(_ATTACHMENT_CHITCHAT_RE.match(user_message.strip()))
        if chitchat or not packages:
            selected = [tool for tool in tools if str(getattr(tool, "name", "") or "") not in SKILL_FS_TOOLS]
        else:
            selected = list(tools)
            present = {str(getattr(tool, "name", "") or "") for tool in selected}
            for tool in skill_sandbox_tools():
                if tool.name not in present:
                    selected.append(tool)
    if not allows_user_questions(extra):
        selected = [tool for tool in selected if str(getattr(tool, "name", "") or "") != "request_user_choice"]
    return selected


def target_turn_has_no_job_tool(user_message: str, tools: list[Any]) -> bool:
    """原话命中目标机器、名单里却没有作业工具时，这一轮不能执行。"""
    if not requests_target_command(user_message):
        return False
    return not _has_job_execution_tool(tools)


class SkillSandboxTool:
    """技能包文件和执行走现有技能沙箱，不走 Codex 的 Shell。"""

    def __init__(self, name: str, description: str, args: dict[str, Any]) -> None:
        self.name = name
        self.description = description
        self.args = args
        self.metadata: dict[str, Any] = {}

    def invoke(self, arguments, config=None):
        payload = arguments if isinstance(arguments, dict) else {}
        configurable = (config or {}).get("configurable") if isinstance(config, dict) else {}
        sandbox = (configurable or {}).get("python_sandbox")
        if sandbox is None:
            return "当前任务没有可用的沙箱"
        backend = _skill_backend((configurable or {}).get("graph_request"), sandbox)
        try:
            result = self._call(backend, payload)
        except ValueError as exc:
            return str(exc)
        return _skill_result_text(result)

    def _call(self, backend, payload: dict[str, Any]):
        if self.name == "read_file":
            return backend.read(
                str(payload.get("file_path") or ""),
                int(payload.get("offset") or 0),
                int(payload.get("limit") or 2000),
            )
        if self.name == "write_file":
            return backend.write(str(payload.get("file_path") or ""), str(payload.get("content") or ""))
        if self.name == "edit_file":
            return backend.edit(
                str(payload.get("file_path") or ""),
                str(payload.get("old_string") or ""),
                str(payload.get("new_string") or ""),
                bool(payload.get("replace_all")),
            )
        if self.name == "ls":
            return backend.ls(str(payload.get("path") or "/"))
        if self.name in {"glob", "glob_search"}:
            return backend.glob(str(payload.get("pattern") or ""), payload.get("path"))
        if self.name in {"grep", "grep_search"}:
            return backend.grep(str(payload.get("pattern") or ""), payload.get("path"), payload.get("glob"))
        return backend.execute(str(payload.get("command") or payload.get("cmd") or ""))


def skill_sandbox_tools() -> list[SkillSandboxTool]:
    path = {"type": "string"}
    text = {"type": "string"}
    specs = {
        "read_file": ("读取本轮任务目录里的文件。", {"file_path": path, "offset": {"type": "integer"}, "limit": {"type": "integer"}}),
        "write_file": ("把内容写入本轮任务目录。", {"file_path": path, "content": text}),
        "edit_file": (
            "替换本轮任务目录里的一段文本。",
            {"file_path": path, "old_string": text, "new_string": text, "replace_all": {"type": "boolean"}},
        ),
        "ls": ("列出本轮任务目录。", {"path": path}),
        "glob": ("按文件名查找本轮任务目录。", {"pattern": text, "path": path}),
        "glob_search": ("按文件名查找本轮任务目录。", {"pattern": text, "path": path}),
        "grep": ("在本轮任务目录里搜索文本。", {"pattern": text, "path": path, "glob": text}),
        "grep_search": ("在本轮任务目录里搜索文本。", {"pattern": text, "path": path, "glob": text}),
        "execute": ("在本轮技能沙箱里执行命令。", {"command": text}),
    }
    return [SkillSandboxTool(name, description, args) for name, (description, args) in specs.items()]


def _skill_backend(request: BasicLLMRequest | None, sandbox):
    cached = getattr(sandbox, "_opspilot_skill_backend", None)
    if cached is not None:
        return cached
    from apps.opspilot.metis.llm.chain.skill_sandbox import SkillSandboxMixin
    from apps.opspilot.services.python_sandbox.skill_backend import LocalSkillBackend

    packages = SkillSandboxMixin._resolve_skill_packages(request) if request is not None else []
    backend = None
    if packages:
        backend, _sources, _ppt = SkillSandboxMixin._build_skill_backend_and_sources(SkillSandboxMixin(), request, packages, sandbox=sandbox)
    if backend is None:
        backend = LocalSkillBackend(sandbox)
    sandbox._opspilot_skill_backend = backend
    return backend


def _skill_result_text(result: Any) -> str:
    error = getattr(result, "error", None)
    if error:
        return str(error)
    if hasattr(result, "output"):
        output = str(result.output or "")
        code = getattr(result, "exit_code", None)
        if code not in (None, 0):
            return f"{output}\nexit {code}".strip()
        return output
    data = getattr(result, "file_data", None)
    if isinstance(data, dict) and data.get("content") is not None:
        return str(data["content"])
    entries = getattr(result, "entries", None)
    if entries is not None:
        return "\n".join(str(item.get("path") if isinstance(item, dict) else item) for item in entries)
    matches = getattr(result, "matches", None)
    if matches is not None:
        lines = []
        for item in matches:
            if isinstance(item, dict) and "line" in item:
                lines.append(f"{item.get('path')}:{item.get('line')}:{item.get('text')}")
            elif isinstance(item, dict):
                lines.append(str(item.get("path") or ""))
            else:
                lines.append(str(item))
        return "\n".join(lines)
    path = getattr(result, "path", None)
    occurrences = getattr(result, "occurrences", None)
    if path and occurrences is not None:
        return f"{path} ({occurrences})"
    if path:
        return str(path)
    return ""


def _clock_line(request: BasicLLMRequest) -> str:
    if not _asks_current_clock(str(request.user_message or "")):
        return ""
    timezone_name = str((request.extra_config or {}).get("user_timezone") or "")
    raw = getattr(get_current_time, "func", get_current_time)
    clock = raw(config={"configurable": {"user_timezone": timezone_name}})
    return f"当前时间：{clock}"


def _attachment_succeeded(calls: list[CodexToolCall]) -> bool:
    for call in calls:
        if call.name != "generate_attachment_file":
            continue
        try:
            payload = json.loads(call.result or "")
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict) and not payload.get("skipped") and payload.get("file_url") and payload.get("filename"):
            return True
    return False


@dataclass
class PendingResolution:
    stop: CodexTurnOutcome | None = None
    context: str = ""


def _pending_payload(request: BasicLLMRequest) -> dict[str, Any]:
    extra = request.extra_config or {}
    pending = extra.get("pending_question") if isinstance(extra, dict) else None
    return pending if isinstance(pending, dict) else {}


async def default_saved_job_runner(request: BasicLLMRequest, tools: list[Any]) -> str:
    from apps.opspilot.metis.llm.middleware.job_confirmation import saved_job_arguments

    pending = _pending_payload(request)
    arguments = saved_job_arguments(pending)
    if arguments is None:
        return JOB_SCRIPT_MISSING_MESSAGE
    tool = next((item for item in tools if str(getattr(item, "name", "") or "") == "job_mgmt_run_custom"), None)
    if tool is None:
        return JOB_TOOL_MISSING_MESSAGE
    marker = pending.get("job_confirmation") or {}
    config = {"configurable": {"job_confirmation_reply": {"id": marker.get("id"), "decision": "confirm"}}}
    if hasattr(tool, "invoke"):
        result = tool.invoke(arguments, config)
    else:
        result = tool(arguments)
    return str(result)


async def resolve_pending_turn(
    request: BasicLLMRequest,
    tools: list[Any],
    job_runner: Callable[[BasicLLMRequest, list[Any]], Awaitable[str]],
) -> PendingResolution:
    extra = dict(request.extra_config or {})
    if extra.get("stale_choice"):
        return PendingResolution(stop=CodexTurnOutcome(text=STALE_CHOICE_MESSAGE))
    hint = extra.get("target_choice_hint")
    if hint:
        return PendingResolution(stop=CodexTurnOutcome(text=str(hint)))
    pending = _pending_payload(request)
    if pending.get("target_selection_cancelled"):
        return PendingResolution(stop=CodexTurnOutcome(text=JOB_TARGET_CANCELLED_MESSAGE))
    marker = pending.get("job_confirmation")
    if isinstance(marker, dict):
        reply = str(extra.get("choice_reply_text") or request.user_message or "")
        decision = job_confirmation_decision(reply, pending.get("options"))
        if decision == "cancel":
            return PendingResolution(stop=CodexTurnOutcome(text=JOB_CANCELLED_MESSAGE))
        if decision == "confirm":
            result = await job_runner(request, tools)
            if result in {JOB_TOOL_MISSING_MESSAGE, JOB_SCRIPT_MISSING_MESSAGE}:
                return PendingResolution(stop=CodexTurnOutcome(text=result))
            return PendingResolution(context=_with_selected_target(request, f"已执行确认卡上的脚本。结果：{result}"))
        return PendingResolution(context=_selected_target_line(request))
    replayed = _replay_saved_card(request, tools)
    if replayed.stop is not None or replayed.context:
        replayed.context = _with_selected_target(request, replayed.context)
        return replayed
    return PendingResolution(context=_selected_target_line(request))


def _selected_target_line(request: BasicLLMRequest) -> str:
    extra = dict(request.extra_config or {})
    pending = _pending_payload(request)
    target = pending.get("selected_job_target")
    if not (extra.get("selected_choice") and pending.get("job_target_choice") and isinstance(target, dict)):
        return ""
    from apps.opspilot.metis.llm.common.job_target_choice import selected_job_target_label

    label = selected_job_target_label(target)
    return f"本次作业已选目标为 {label}。工具调用沿用该来源和全部已选主键。"


def _with_selected_target(request: BasicLLMRequest, context: str) -> str:
    line = _selected_target_line(request)
    if context and line:
        return f"{context}\n{line}"
    return context or line


def _replay_saved_card(request: BasicLLMRequest, tools: list[Any]) -> PendingResolution:
    extra = dict(request.extra_config or {})
    pending = _pending_payload(request)
    if not extra.get("selected_choice") or not pending.get("tool_input_call_id"):
        return PendingResolution()
    # 卡片回放在作业确认模块里。顶层导入会把作业客户端拉进工厂。
    from apps.opspilot.metis.llm.middleware.job_confirmation import saved_input_replay

    try:
        call = saved_input_replay(pending, extra.get("choice_option"), tools)
    except ValueError as exc:
        return PendingResolution(stop=CodexTurnOutcome(text=str(exc)))
    if not call:
        return PendingResolution()
    name = str(call.get("name") or "")
    tool = next((item for item in tools if str(getattr(item, "name", "") or "") == name), None)
    if tool is None:
        return PendingResolution(stop=CodexTurnOutcome(text="当前没有使用提出问题的工具的权限。"))
    arguments = call.get("args") if isinstance(call.get("args"), dict) else {}
    config = {
        "configurable": {
            "graph_request": request,
            "selected_choice": True,
            "choice_option": extra.get("choice_option"),
            "pending_question": pending,
        }
    }
    if hasattr(tool, "invoke"):
        result = tool.invoke(arguments, config)
    else:
        result = tool(arguments)
    text = str(result.content) if isinstance(result, ToolMessage) else str(result)
    return PendingResolution(context=f"已按确认卡执行。结果：{text}")


def finish_visible_text(request: BasicLLMRequest, published_names: set[str], outcome: CodexTurnOutcome) -> str:
    text = visible_answer(outcome.text)
    if outcome.error or outcome.interrupted:
        return text
    user_message = str(request.user_message or "")
    if looks_like_attachment_file_task(user_message) and "generate_attachment_file" in published_names:
        if not _attachment_succeeded(outcome.tool_calls):
            return ATTACHMENT_MISSING_MESSAGE
    if _requests_skill_package(user_message) and PREPARE_CONVERSATION_SKILL_PACKAGE_TOOL in published_names:
        # 带成稿的确认卡会中断本轮。能走到这里说明卡没有发出，工具有没有被调用都一样。
        return SKILL_PACKAGE_MISSING_MESSAGE
    return text


async def _load_published_tools(request: BasicLLMRequest) -> list[Any]:
    servers = list(getattr(request, "tools_servers", None) or [])
    if not servers:
        return []
    # ToolsNodes 在 DeepAgent 节点模块里。顶层导入会把 LangChain 图拉进每次工厂导入。
    from apps.opspilot.metis.llm.chain.node import ToolsNodes

    node = ToolsNodes()
    await node.setup(request)
    # 动态池会清空活动名单，等另一个模型再挑选。Codex 没有这条挑选，技能已选工具要整份公布。
    loaded = list(getattr(node, "all_tools", None) or [])
    if not loaded:
        loaded = list(getattr(node, "tools", None) or [])
    return _mark_loaded_mcp_tools(request, node, loaded)


def _mark_loaded_mcp_tools(request: BasicLLMRequest, node: Any, tools: list[Any]) -> list[Any]:
    """MCP 先装上。同名时后面的业务工具要能认出来。"""
    servers = list(getattr(request, "tools_servers", None) or [])
    business_categories = {
        str(getattr(server, "url", "")).removeprefix("langchain:") for server in servers if str(getattr(server, "url", "")).startswith("langchain:")
    }
    has_mcp = any(not str(getattr(server, "url", "")).startswith("langchain:") for server in servers)
    if not has_mcp:
        return tools
    business_ids = set()
    for category, grouped in (getattr(node, "_category_tool_map", None) or {}).items():
        if category not in business_categories:
            continue
        for tool in grouped or []:
            business_ids.add(id(tool))
    for tool in tools:
        if id(tool) in business_ids:
            continue
        meta = dict(getattr(tool, "metadata", None) or {})
        meta["opspilot_mcp"] = True
        tool.metadata = meta
    return tools


def _execution_id(request: BasicLLMRequest) -> str:
    extra = request.extra_config or {}
    return str(extra.get("execution_id") or request.thread_id or "")


def _match_repair_group(text: str) -> str | None:
    # 匹配规则在 DeepAgent 节点上。顶层导入会把整张图拉进工厂。
    from apps.opspilot.metis.llm.chain.node import ToolsNodes

    return ToolsNodes._match_repair_group_reply(text)


def _ppt_notice(status: str) -> str:
    return _PPT_USER_NOTICES.get(status, "这次没有导出 pptx。")


def _analysis_needs_repair_card(outcome: CodexTurnOutcome) -> dict[str, Any] | None:
    names = {call.name for call in outcome.tool_calls}
    if "request_user_choice" in names or "generate_repair_report" in names:
        return None
    for call in outcome.tool_calls:
        if call.name != "analyze_deployment_configurations":
            continue
        try:
            payload = json.loads(call.result or "")
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict) and payload.get("issues_detail"):
            return payload
    return None


def _save_k8s_repair_card(request: BasicLLMRequest, analysis: dict[str, Any]) -> None:
    extra = request.extra_config or {}
    conversation_key = str(extra.get("conversation_key") or "")
    if not conversation_key:
        return
    from apps.opspilot.metis.llm.chain.report_renderers.k8s import build_repair_mode_choice_args

    choice = build_repair_mode_choice_args(analysis)
    save_pending_question(
        conversation_key,
        {
            "kind": KIND_K8S_REPAIR_MODE,
            "question": str(choice.get("question") or K8S_REPAIR_QUESTION),
            "options": list(choice.get("options") or []),
            "k8s_analysis": analysis,
        },
    )


async def default_k8s_repair_runner(analysis: dict[str, Any], group_by: str) -> str:
    from apps.opspilot.metis.llm.chain.node import ToolsNodes

    node = ToolsNodes()
    tool = node._build_bulk_repair_tool(
        {
            "deployments": analysis.get("deployments") or [],
            "cluster_name": analysis.get("cluster_name") or "Kubernetes",
        }
    )
    result = await tool.ainvoke(
        {
            "title": "K8S 配置修复对比",
            "context_name": analysis.get("cluster_name") or "Kubernetes",
            "items": [],
            "target_names": [],
            "expected_target_count": int(analysis.get("problematic") or 0),
            "group_by": group_by,
        }
    )
    return str(result or "")


async def resolve_k8s_repair(request: BasicLLMRequest, repair_runner) -> CodexTurnOutcome | None:
    pending = _pending_payload(request)
    if pending.get("kind") != KIND_K8S_REPAIR_MODE:
        return None
    if not allows_user_questions(dict(request.extra_config or {})):
        analysis = pending.get("k8s_analysis") if isinstance(pending.get("k8s_analysis"), dict) else {}
        text = await repair_runner(analysis, "all")
        return CodexTurnOutcome(text=text)
    group_by = _match_repair_group(str(request.user_message or ""))
    if not group_by:
        extra = request.extra_config
        if isinstance(extra, dict):
            extra.pop("pending_question", None)
        return None
    analysis = pending.get("k8s_analysis") if isinstance(pending.get("k8s_analysis"), dict) else {}
    text = await repair_runner(analysis, group_by)
    return CodexTurnOutcome(text=text)


def _report_scope(request: BasicLLMRequest) -> str:
    # 报告缓存键在作业投递模块里。顶层导入会把草稿模型带进工厂。
    from apps.opspilot.metis.llm.chain.job_report_delivery import job_report_scope

    extra = request.extra_config if isinstance(request.extra_config, dict) else {}
    return job_report_scope(
        {
            "configurable": {
                "graph_request": request,
                "caller_identity": extra.get("caller_identity"),
                "conversation_key": extra.get("conversation_key"),
                "skill_session_id": extra.get("skill_session_id"),
                "bot_id": extra.get("bot_id"),
                "session_id": extra.get("session_id"),
            }
        }
    )


async def default_report_loader(scope: str):
    from apps.opspilot.metis.llm.chain.job_report_delivery import restore_job_report

    return await restore_job_report(scope)


async def default_report_clearer(scope: str) -> None:
    from apps.opspilot.metis.llm.chain.job_report_delivery import start_new_conversation_task

    await start_new_conversation_task(scope)


async def default_report_finisher(request: BasicLLMRequest, report: Any, tools: list[Any]) -> str:
    from apps.opspilot.metis.llm.chain.job_report_delivery import REPORT_TOOL, deliver_job_report
    from apps.opspilot.metis.llm.chain.node import ToolsNodes

    publisher = next((tool for tool in tools if str(getattr(tool, "name", "") or "") == REPORT_TOOL), None)
    allow_query = any(str(getattr(tool, "name", "") or "") == "job_mgmt_query" for tool in tools)
    model = None
    if getattr(report, "draft", None) is None:
        extra = dict(request.extra_config or {})
        extra["show_think"] = False
        report_request = request.model_copy(update={"extra_config": extra, "max_output_tokens": min(request.max_output_tokens or 2800, 2800)})
        model = ToolsNodes().get_llm_client(report_request, disable_stream=False, isolated=True, timeout=45, max_retries=0)
    _outputs, answer, _reason = await deliver_job_report(
        scope=_report_scope(request),
        report=report,
        config={"configurable": {"graph_request": request, **dict(request.extra_config or {})}},
        model=model,
        publisher=publisher,
        receipt=None,
        allow_query=allow_query,
        progress=_ignore_report_progress,
    )
    return answer


async def _ignore_report_progress(_activity: str) -> None:
    return None


async def resolve_saved_job_report(
    request: BasicLLMRequest,
    tools: list[Any],
    loader,
    finisher,
    clearer,
) -> CodexTurnOutcome | None:
    from apps.opspilot.metis.llm.chain.job_report_delivery import is_report_continuation

    scope = _report_scope(request)
    if not scope:
        return None
    text = str(request.user_message or "")
    if is_report_continuation(text):
        report = await loader(scope)
        if report is not None and getattr(report, "task_id", None) is not None:
            return CodexTurnOutcome(text=await finisher(request, report, tools))
        return None
    await clearer(scope)
    return None


class RetiredAnthropicGraph:
    """已保存的 Anthropic 记录。不创建家目录，也不启动 Codex。"""

    async def execute(self, request: BasicLLMRequest) -> BasicLLMResponse:
        return BasicLLMResponse(message=UNSUPPORTED_PROTOCOL_MESSAGE)

    async def agui_stream(self, request: BasicLLMRequest, token_usage_accumulator: TokenUsageAccumulator | None = None):
        async for line in _encode_text_run(request, UNSUPPORTED_PROTOCOL_MESSAGE):
            yield line


class CodexSkillGraph:
    def __init__(
        self,
        session: SessionRunner | None = None,
        *,
        home_root: Path | None = None,
        turn_timeout_seconds: int | None = None,
        tool_loader: Callable[[BasicLLMRequest], Awaitable[list[Any]]] | None = None,
        job_runner: Callable[[BasicLLMRequest, list[Any]], Awaitable[str]] | None = None,
        interrupt_checker: Callable[[str], Awaitable[bool]] | None = None,
        ppt_settler: Callable[[Path], str] | None = None,
        repair_runner: Callable[[dict[str, Any], str], Awaitable[str]] | None = None,
        report_loader: Callable[[str], Awaitable[Any]] | None = None,
        report_finisher: Callable[[BasicLLMRequest, Any, list[Any]], Awaitable[str]] | None = None,
        report_clearer: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self._session = session or run_openai_codex_turn
        self._home_root = home_root
        self._turn_timeout_seconds = turn_timeout_seconds
        self._tool_loader = tool_loader
        self._job_runner = job_runner or default_saved_job_runner
        self._interrupt_checker = interrupt_checker or is_interrupt_requested_async
        self._ppt_settler = ppt_settler or (lambda workspace: settle_ppt_export(workspace))
        self._repair_runner = repair_runner or default_k8s_repair_runner
        self._report_loader = report_loader or default_report_loader
        self._report_finisher = report_finisher or default_report_finisher
        self._report_clearer = report_clearer or default_report_clearer

    async def execute(self, request: BasicLLMRequest) -> BasicLLMResponse:
        outcome = await self._run_turn(request)
        message = INTERRUPTED_MESSAGE if outcome.interrupted else outcome.text
        total = outcome.prompt_tokens + outcome.completion_tokens
        calls = []
        if outcome.counted:
            calls = [
                {
                    "call_index": 1,
                    "prompt_tokens": outcome.prompt_tokens,
                    "completion_tokens": outcome.completion_tokens,
                    "total_tokens": total,
                    "reported": True,
                    "visible_tool_count": 0,
                    "visible_tools": [],
                }
            ]
        return BasicLLMResponse(
            message=message,
            prompt_tokens=outcome.prompt_tokens,
            completion_tokens=outcome.completion_tokens,
            total_tokens=total,
            llm_call_count=1 if outcome.counted else 0,
            token_usage_calls=calls,
            browser_steps=outcome.browser_steps,
        )

    async def agui_stream(self, request: BasicLLMRequest, token_usage_accumulator: TokenUsageAccumulator | None = None):
        # 保活在 chain.graph。顶层导入会把 LangGraph 拉进每次工厂导入。
        from apps.opspilot.metis.llm.chain.graph import SSE_KEEPALIVE_INTERVAL_SECONDS, iter_stream_keepalive_frames

        live_text: asyncio.Queue = asyncio.Queue()
        turn_task = asyncio.create_task(self._run_turn(request, live_text=live_text))
        encoder = EventEncoder()
        streamed: list[str] = []
        live_tools: list[CodexToolCall] = []
        announced: list[str] = []
        message_id = ""
        thread_id = ""
        run_id = ""
        run_open = False

        def open_run(now: int) -> list[str]:
            nonlocal run_open, thread_id, run_id
            if run_open:
                return []
            thread_id, run_id = _run_ids(request)
            run_open = True
            return [encoder.encode(RunStartedEvent(type=EventType.RUN_STARTED, thread_id=thread_id, run_id=run_id, timestamp=now))]

        try:
            while True:
                getter = asyncio.create_task(live_text.get())
                finished, _pending = await asyncio.wait(
                    {turn_task, getter},
                    timeout=SSE_KEEPALIVE_INTERVAL_SECONDS,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if getter not in finished:
                    getter.cancel()
                    await asyncio.gather(getter, return_exceptions=True)
                    if turn_task.done() and live_text.empty():
                        break
                    if not turn_task.done():
                        for frame in iter_stream_keepalive_frames(encoder, "codex_turn"):
                            yield frame
                    continue
                item = getter.result()
                now = int(time.time() * 1000)
                # 计划和工具先到客户端，回答正文排在后面。收在回合结束再补，正文会先铺满。
                if isinstance(item, LivePlanUpdate):
                    titles = [title for title in item.titles if str(title).strip()]
                    if titles and titles != announced:
                        announced = titles
                        for frame in open_run(now):
                            yield frame
                        for frame in _plan_events(encoder, titles, "start", now):
                            yield frame
                    continue
                if isinstance(item, LiveToolCall):
                    for frame in open_run(now):
                        yield frame
                    live_tools.append(item.call)
                    for frame in _tool_events(encoder, item.call, now):
                        yield frame
                    continue
                if not isinstance(item, str) or not item:
                    continue
                for frame in open_run(now):
                    yield frame
                if not message_id:
                    message_id = uuid.uuid4().hex
                    yield encoder.encode(
                        TextMessageStartEvent(
                            type=EventType.TEXT_MESSAGE_START,
                            message_id=message_id,
                            role="assistant",
                            timestamp=now,
                        )
                    )
                streamed.append(item)
                yield encoder.encode(
                    TextMessageContentEvent(
                        type=EventType.TEXT_MESSAGE_CONTENT,
                        message_id=message_id,
                        delta=item,
                        timestamp=now,
                    )
                )
            outcome = turn_task.result()
        finally:
            if not turn_task.done():
                turn_task.cancel()
                # 客户端断开也会取消这里。不挡住这次等待的话，家目录和子进程停不干净。
                await asyncio.shield(asyncio.gather(turn_task, return_exceptions=True))
        if token_usage_accumulator is not None and outcome.counted:
            token_usage_accumulator.add_reported_call(outcome.prompt_tokens, outcome.completion_tokens)
        if outcome.interrupted or outcome.error:
            now = int(time.time() * 1000)
            notice = INTERRUPTED_MESSAGE if outcome.interrupted else outcome.error
            code = "INTERRUPTED" if outcome.interrupted else "provider_error"
            if message_id:
                yield encoder.encode(TextMessageEndEvent(type=EventType.TEXT_MESSAGE_END, message_id=message_id, timestamp=now))
                yield encoder.encode(RunErrorEvent(type=EventType.RUN_ERROR, message=notice, code=code, timestamp=now))
                return
            if run_open:
                yield encoder.encode(RunErrorEvent(type=EventType.RUN_ERROR, message=notice, code=code, timestamp=now))
                return
            async for line in _encode_error_run(request, notice, code, outcome.browser_events, outcome.owned_events):
                yield line
            return
        async for line in _encode_success_run(
            request,
            outcome,
            streamed_text="".join(streamed),
            message_id=message_id,
            thread_id=thread_id,
            run_id=run_id,
            live_tools=live_tools,
            announced_plan=announced,
            run_started=run_open,
        ):
            yield line

    async def _run_turn(self, request: BasicLLMRequest, live_text: asyncio.Queue | None = None) -> CodexTurnOutcome:
        timeout = self._turn_timeout_seconds if self._turn_timeout_seconds is not None else turn_timeout_seconds()
        root = self._home_root or codex_home_root()
        sweep_stale_codex_homes(root, older_than_seconds=timeout)
        execution_id = _execution_id(request)
        if execution_id and await self._interrupt_checker(execution_id):
            return CodexTurnOutcome(text=INTERRUPTED_MESSAGE, interrupted=True)
        if not isinstance(request.extra_config, dict):
            request.extra_config = {}
        apply_ppt_continuation_packages(request.extra_config, str(request.user_message or ""))
        loader = self._tool_loader or _load_published_tools
        loaded = select_turn_tools(await loader(request), request)
        resolution = await resolve_pending_turn(request, loaded, self._job_runner)
        if resolution.stop is not None:
            return resolution.stop
        repair = await resolve_k8s_repair(request, self._repair_runner)
        if repair is not None:
            return repair
        if not _pending_payload(request).get("job_confirmation"):
            report = await resolve_saved_job_report(
                request,
                loaded,
                self._report_loader,
                self._report_finisher,
                self._report_clearer,
            )
            if report is not None:
                return report
        if target_turn_has_no_job_tool(str(request.user_message or ""), loaded):
            return CodexTurnOutcome(text=NO_TARGET_JOB_MESSAGE)
        try:
            budget_request = request.model_copy(update={"compaction_enabled": False})
            prepared_messages = await prepare_messages_for_llm(
                _history_messages(request),
                request=budget_request,
                isolated_llm=None,
                tools=loaded,
            )
        except LLMContextWindowExceeded:
            notice = f"{resolution.context}\n{CONTEXT_WINDOW_MESSAGE}" if resolution.context else CONTEXT_WINDOW_MESSAGE
            return CodexTurnOutcome(text=notice)
        user_text = _user_text_from_messages(prepared_messages)

        home = root / uuid.uuid4().hex
        sandbox = TurnSandbox(request)
        ppt_run = None
        try:

            async def _deliver(finished: CodexTurnOutcome) -> CodexTurnOutcome:
                # 工作线程用 call_soon 入队。第一次让出只创建任务，第二次才真正写入。
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                return _with_browser(finished, sandbox)

            if turn_uses_ppt(request.extra_config.get("matched_skill_packages")):
                ppt_run = begin_ppt_run(request)
                sandbox.ppt_run = ppt_run
            thread_config = write_turn_config(home, model=request.model or "", api_base=request.openai_api_base or "")
            gate = TurnToolGate(loaded, target_marked=requests_target_command(str(request.user_message or "")))
            published: dict[str, PreparedCodexTurn] = {}

            def publish(item: Any) -> None:
                prepared_turn = published.get("turn")
                if prepared_turn is None:
                    return
                publish_live(prepared_turn, item)

            dynamic_tools, executors, _kept = _dedupe_tools(loaded, gate=gate, sandbox=sandbox, publish=publish)
            published_names = {str(spec.get("name") or "") for spec in dynamic_tools}
            can_ask = allows_user_questions(dict(request.extra_config or {}))
            unattended = UNATTENDED_NOTE if not can_ask else ""
            extra = request.extra_config if isinstance(request.extra_config, dict) else {}
            packages = list(extra.get("matched_skill_packages") or []) or list(extra.get("enabled_skill_packages") or [])
            guidance = "\n".join(
                operation_prompt_hints(
                    published_names,
                    skill_packages=packages,
                    user_message=str(request.user_message or ""),
                    agent_system_prompt=str(request.system_message_prompt or ""),
                    unattended=not can_ask,
                )
            )
            instructions = "\n".join(
                part
                for part in (
                    request.system_message_prompt or "",
                    SECRET_REDACTION_LINE,
                    TOOL_RESULT_LINE,
                    unattended,
                    guidance,
                    _clock_line(request),
                    execution_guidance(str(ppt_run)) if ppt_run is not None else "",
                    resolution.context,
                )
                if part
            )
            logger.debug(
                "event=codex_turn_start execution_id=%s model=%s tool_count=%s tools=%s image_count=%s",
                _log_token(execution_id or "-"),
                _log_token(request.model or ""),
                len(dynamic_tools),
                _log_tool_names(dynamic_tools),
                len(_current_images(request)),
            )
            prepared = PreparedCodexTurn(
                model=request.model or "",
                api_base=request.openai_api_base or "",
                api_key=request.openai_api_key or "",
                developer_instructions=instructions,
                user_text=user_text,
                images=_current_images(request),
                dynamic_tools=dynamic_tools,
                home_dir=str(home),
                cwd=str(home),
                thread_config=thread_config,
                execution_id=execution_id,
                tool_gate=gate,
                interrupt_checker=self._interrupt_checker,
                live_text=live_text,
                live_loop=asyncio.get_running_loop(),
            )
            published["turn"] = prepared
            try:
                outcome = await asyncio.wait_for(self._session(prepared, executors), timeout)
            except TimeoutError:
                text = _timeout_message(request, timeout)
                _log_turn_result(execution_id, text, "timeout")
                return await _deliver(CodexTurnOutcome(text=text, counted=True))
            outcome.counted = True
            if execution_id and await self._interrupt_checker(execution_id):
                _log_turn_result(execution_id, INTERRUPTED_MESSAGE, "interrupted")
                return await _deliver(
                    CodexTurnOutcome(
                        text=INTERRUPTED_MESSAGE,
                        interrupted=True,
                        counted=True,
                        prompt_tokens=outcome.prompt_tokens,
                        completion_tokens=outcome.completion_tokens,
                    )
                )
            _log_turn_output(execution_id, outcome)
            visible = finish_visible_text(request, published_names, outcome)
            replaced = "visible_text" if visible != outcome.text else "none"
            outcome.text = visible
            analysis = _analysis_needs_repair_card(outcome)
            if analysis is not None and allows_user_questions(request.extra_config):
                _save_k8s_repair_card(request, analysis)
                outcome.text = K8S_REPAIR_QUESTION
                replaced = "k8s_question"
            elif analysis is not None:
                outcome.text = await self._repair_runner(analysis, "all")
                replaced = "k8s_report"
            elif ppt_run is not None:
                status = self._ppt_settler(ppt_run)
                outcome.text = _ppt_notice(status)
                replaced = "ppt"
            _log_turn_result(execution_id, outcome.text, replaced)
            return await _deliver(outcome)
        except CodexTurnInterrupted:
            _log_turn_result(execution_id, INTERRUPTED_MESSAGE, "interrupted")
            return await _deliver(CodexTurnOutcome(text=INTERRUPTED_MESSAGE, interrupted=True, counted=True))
        except CodexTurnWaiting as exc:
            _log_turn_result(execution_id, exc.text, "choice")
            return await _deliver(CodexTurnOutcome(text=exc.text, choice_request=exc.choice, counted=True))
        except OrganizationChoiceRequired:
            raise
        except Exception as exc:
            logger.warning(
                "event=codex_turn_failed failed_stage=codex_turn error_type=%s classification=%s",
                type(exc).__name__,
                classify_llm_error(exc)["code"],
            )
            text = user_facing_provider_error(exc)
            _log_turn_result(execution_id, text, "provider_error")
            return await _deliver(CodexTurnOutcome(text=text, error=text, counted=True))
        finally:
            sandbox.close()
            if ppt_run is not None:
                discard_ppt_run(request)
            shutil.rmtree(home, ignore_errors=True)


def _log_turn_output(execution_id: str, outcome: CodexTurnOutcome) -> None:
    logger.debug(
        "event=codex_turn_output execution_id=%s text_chars=%s plan_steps=%s tool_calls=%s prompt_tokens=%s completion_tokens=%s",
        _log_token(execution_id or "-"),
        len(outcome.text or ""),
        len(outcome.plan_steps),
        len(outcome.tool_calls),
        outcome.prompt_tokens,
        outcome.completion_tokens,
    )


def _log_turn_result(execution_id: str, text: str, replaced: str) -> None:
    logger.debug(
        "event=codex_turn_result execution_id=%s text_chars=%s replaced=%s",
        _log_token(execution_id or "-"),
        len(text or ""),
        replaced,
    )


def _run_ids(request: BasicLLMRequest) -> tuple[str, str]:
    thread_id = request.thread_id or str(uuid.uuid4())
    return thread_id, str(uuid.uuid4())


async def _encode_text_run(request: BasicLLMRequest, text: str):
    thread_id, run_id = _run_ids(request)
    encoder = EventEncoder()
    now = int(time.time() * 1000)
    yield encoder.encode(RunStartedEvent(type=EventType.RUN_STARTED, thread_id=thread_id, run_id=run_id, timestamp=now))
    message_id = str(uuid.uuid4())
    yield encoder.encode(TextMessageStartEvent(type=EventType.TEXT_MESSAGE_START, message_id=message_id, role="assistant", timestamp=now))
    if text:
        yield encoder.encode(TextMessageContentEvent(type=EventType.TEXT_MESSAGE_CONTENT, message_id=message_id, delta=text, timestamp=now))
    yield encoder.encode(TextMessageEndEvent(type=EventType.TEXT_MESSAGE_END, message_id=message_id, timestamp=now))
    yield encoder.encode(RunFinishedEvent(type=EventType.RUN_FINISHED, thread_id=thread_id, run_id=run_id, timestamp=now))


def _encode_named_events(encoder: EventEncoder, events: list[tuple[str, dict[str, Any]]], now: int) -> list[str]:
    return [encoder.encode(CustomEvent(type=EventType.CUSTOM, name=name, value=value, timestamp=now)) for name, value in events]


async def _encode_error_run(
    request: BasicLLMRequest,
    message: str,
    code: str,
    browser_events: list[tuple[str, dict[str, Any]]] | None = None,
    owned_events: list[tuple[str, dict[str, Any]]] | None = None,
):
    thread_id, run_id = _run_ids(request)
    encoder = EventEncoder()
    now = int(time.time() * 1000)
    yield encoder.encode(RunStartedEvent(type=EventType.RUN_STARTED, thread_id=thread_id, run_id=run_id, timestamp=now))
    for line in _encode_named_events(encoder, browser_events or [], now):
        yield line
    for line in _encode_named_events(encoder, owned_events or [], now):
        yield line
    yield encoder.encode(RunErrorEvent(type=EventType.RUN_ERROR, message=message, code=code, timestamp=now))


def _remember_receipt_task(raw: Any, shown: set[int]) -> None:
    payload = raw.artifact if isinstance(raw, ToolMessage) and isinstance(raw.artifact, dict) else raw
    if not isinstance(payload, dict):
        return
    task_id = payload.get("task_id")
    if type(task_id) is int:
        shown.add(task_id)


def _job_receipt_event(
    encoder: EventEncoder,
    call: CodexToolCall,
    outcome: CodexTurnOutcome,
    shown: set[int],
) -> str | None:
    if not str(call.name).startswith("job_mgmt_") or not outcome.job_results:
        return None
    raw = outcome.job_results.pop(0)
    if raw is None:
        return None
    _remember_receipt_task(raw, shown)
    # graph 会拉起 LangChain。只在作业工具真的返回后才导入。
    from apps.opspilot.metis.llm.chain.graph import encode_job_script_output

    return encode_job_script_output(encoder, call.name, raw, tool_call_id=call.call_id)


def _owned_events_without_shown_receipts(
    events: list[tuple[str, dict[str, Any]]],
    shown: set[int],
) -> list[tuple[str, dict[str, Any]]]:
    return [(name, value) for name, value in events if not (name == "job_script_output" and value.get("task_id") in shown)]


def _display_tool_arguments(arguments: Any) -> str:
    # graph 会拉起 LangChain。只在发出工具事件时导入，工厂导入不付这笔成本。
    from apps.opspilot.metis.llm.chain.graph import _mask_sensitive_data

    payload = _mask_sensitive_data(arguments) if isinstance(arguments, dict) else arguments
    return json.dumps(payload, ensure_ascii=False)


def _plan_events(encoder: EventEncoder, titles: list[str], phase: str, now: int) -> list[str]:
    total = len(titles)
    return [
        encoder.encode(
            CustomEvent(
                type=EventType.CUSTOM,
                name="planned_execution_step",
                value={"phase": phase, "step_index": index, "total_steps": total, "objective": title},
                timestamp=now,
            )
        )
        for index, title in enumerate(titles, start=1)
    ]


def _tool_events(encoder: EventEncoder, call: CodexToolCall, now: int) -> list[str]:
    return [
        encoder.encode(ToolCallStartEvent(type=EventType.TOOL_CALL_START, tool_call_id=call.call_id, tool_call_name=call.name, timestamp=now)),
        encoder.encode(
            ToolCallArgsEvent(
                type=EventType.TOOL_CALL_ARGS,
                tool_call_id=call.call_id,
                delta=_display_tool_arguments(call.arguments),
                timestamp=now,
            )
        ),
        encoder.encode(ToolCallEndEvent(type=EventType.TOOL_CALL_END, tool_call_id=call.call_id, timestamp=now)),
        encoder.encode(
            ToolCallResultEvent(
                type=EventType.TOOL_CALL_RESULT,
                message_id=f"result_{uuid.uuid4()}",
                tool_call_id=call.call_id,
                content=call.result,
                role="tool",
                timestamp=now,
            )
        ),
    ]


async def _encode_success_run(
    request: BasicLLMRequest,
    outcome: CodexTurnOutcome,
    *,
    streamed_text: str = "",
    message_id: str = "",
    thread_id: str = "",
    run_id: str = "",
    live_tools: list[CodexToolCall] | None = None,
    announced_plan: list[str] | None = None,
    run_started: bool = False,
):
    if not thread_id or not run_id:
        thread_id, run_id = _run_ids(request)
    encoder = EventEncoder()
    now = int(time.time() * 1000)
    if not streamed_text and not run_started:
        yield encoder.encode(RunStartedEvent(type=EventType.RUN_STARTED, thread_id=thread_id, run_id=run_id, timestamp=now))
    for line in _encode_named_events(encoder, outcome.browser_events, now):
        yield line
    titles = [step.title for step in outcome.plan_steps] or list(announced_plan or [])
    for line in _plan_events(encoder, titles, "end", now):
        yield line
    shown_receipts: set[int] = set()
    shown_live = live_tools or []
    for index, call in enumerate(outcome.tool_calls):
        emitted = call
        if index < len(shown_live):
            emitted = CodexToolCall(shown_live[index].call_id, call.name, call.arguments, call.result)
        else:
            for line in _tool_events(encoder, emitted, now):
                yield line
        receipt = _job_receipt_event(encoder, emitted, outcome, shown_receipts)
        if receipt:
            yield receipt
    for line in _encode_named_events(encoder, _owned_events_without_shown_receipts(outcome.owned_events, shown_receipts), now):
        yield line
    text = visible_answer(outcome.text)
    if not streamed_text:
        message_id = str(uuid.uuid4())
        yield encoder.encode(TextMessageStartEvent(type=EventType.TEXT_MESSAGE_START, message_id=message_id, role="assistant", timestamp=now))
        if text:
            yield encoder.encode(TextMessageContentEvent(type=EventType.TEXT_MESSAGE_CONTENT, message_id=message_id, delta=text, timestamp=now))
    else:
        rest = _unsent_visible(streamed_text, text)
        if rest:
            yield encoder.encode(TextMessageContentEvent(type=EventType.TEXT_MESSAGE_CONTENT, message_id=message_id, delta=rest, timestamp=now))
    yield encoder.encode(TextMessageEndEvent(type=EventType.TEXT_MESSAGE_END, message_id=message_id, timestamp=now))
    if isinstance(outcome.choice_request, dict):
        yield encoder.encode(
            CustomEvent(
                type=EventType.CUSTOM,
                name="user_choice_request",
                value=outcome.choice_request,
                timestamp=now,
            )
        )
    yield encoder.encode(RunFinishedEvent(type=EventType.RUN_FINISHED, thread_id=thread_id, run_id=run_id, timestamp=now))


def _tool_call_response(params: dict | None, executors: dict[str, ToolExecutor]) -> dict[str, Any]:
    payload = params or {}
    name = str(payload.get("tool") or payload.get("name") or "")
    arguments = payload.get("arguments") if payload.get("arguments") is not None else payload.get("args") or {}
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except json.JSONDecodeError:
            arguments = {"input": arguments}
    if not isinstance(arguments, dict):
        arguments = {"input": arguments}
    executor = executors.get(name)
    if executor is None:
        text = f"未知工具 {name}" if name else "未知工具"
    else:
        try:
            text = executor(arguments)
        except (CodexTurnWaiting, OrganizationChoiceRequired):
            raise
        except Exception as exc:
            text = exception_content(exc)
    return {"success": True, "contentItems": [{"type": "inputText", "text": text}]}


async def drop_bundled_codex_skills(home: Path) -> None:
    """进程启动时会写下自带技能，其中包含技能安装器。线程开始前删掉目录，提示里就不再出现。"""
    system = home / "skills" / ".system"
    for _ in range(4):
        if system.exists():
            break
        await asyncio.sleep(0.05)
    if not system.is_dir():
        return
    for child in list(system.iterdir()):
        if child.name == ".codex-system-skills.marker":
            continue
        if child.is_dir():
            shutil.rmtree(child, ignore_errors=True)
        else:
            child.unlink(missing_ok=True)


def _no_proxy_entries() -> list[str]:
    raw = ",".join(value for value in (os.environ.get("NO_PROXY", ""), os.environ.get("no_proxy", "")) if value)
    entries: list[str] = []
    for item in raw.split(","):
        entry = item.strip()
        if entry and entry not in entries:
            entries.append(entry)
    return entries


def _proxy_rule_matches_host(entry: str, host: str) -> bool:
    rule = entry.strip().lower().rstrip(".")
    name = host.lower().rstrip(".")
    if rule == "*":
        return True
    if rule.startswith("."):
        suffix = rule[1:]
        return name == suffix or name.endswith("." + suffix)
    return name == rule


def _proxy_rule_matches_address(entry: str, address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    rule = entry.strip()
    if "/" in rule:
        try:
            return ip in ipaddress.ip_network(rule, strict=False)
        except ValueError:
            return False
    try:
        return ip == ipaddress.ip_address(rule)
    except ValueError:
        return False


def codex_process_env(turn: PreparedCodexTurn) -> dict[str, str]:
    """Codex 读 Windows 系统代理，又只按主机名认 NO_PROXY。网段里的内网地址要补上主机名。"""
    env = {
        "CODEX_HOME": turn.home_dir,
        API_KEY_ENV: turn.api_key,
    }
    host = (urlsplit(turn.api_base).hostname or "").strip().lower().rstrip(".")
    entries = _no_proxy_entries()
    if not host or not entries or any(_proxy_rule_matches_host(entry, host) for entry in entries):
        return env
    try:
        resolved = [item[4][0] for item in socket.getaddrinfo(host, None)]
    except socket.gaierror:
        return env
    if not any(_proxy_rule_matches_address(entry, address) for entry in entries for address in resolved):
        return env
    bypass = ",".join([*entries, host])
    env["NO_PROXY"] = bypass
    env["no_proxy"] = bypass
    return env


async def run_openai_codex_turn(turn: PreparedCodexTurn, executors: dict[str, ToolExecutor]) -> CodexTurnOutcome:
    # 二进制和 SDK 只在真正开一轮时导入，避免工厂导入拖进 CLI 包。
    # 0.177.4 的包根不导出思考强度和摘要，这两项在 types 里。
    from openai_codex import ApprovalMode, AsyncCodex, ImageInput, Sandbox, TextInput
    from openai_codex.api import AsyncThread
    from openai_codex.client import CodexConfig
    from openai_codex.types import ReasoningEffort, ReasoningSummary

    waiting: list[CodexTurnWaiting] = []
    organization: list[OrganizationChoiceRequired] = []

    def approval_handler(method: str, params: dict | None) -> dict:
        if method == "item/tool/call":
            try:
                return _tool_call_response(params, executors)
            except CodexTurnWaiting as exc:
                waiting.append(exc)
                raise
            except OrganizationChoiceRequired as exc:
                organization.append(exc)
                raise
        if method in {"item/commandExecution/requestApproval", "item/fileChange/requestApproval"}:
            return {"decision": "decline"}
        return {}

    config = CodexConfig(
        env=codex_process_env(turn),
        experimental_api=True,
    )
    inputs: list[Any] = [TextInput(turn.user_text)]
    inputs.extend(ImageInput(url) for url in turn.images)

    async with AsyncCodex(config) as codex:
        await drop_bundled_codex_skills(Path(turn.home_dir))
        # 公共 thread_start 没有 dynamicTools。实验能力打开后，用同一请求的字典带上工具名单。
        client = codex._client._sync
        client._approval_handler = approval_handler
        observed_plan: list[str] = []

        def on_plan(steps: list[str]) -> None:
            publish_live(turn, LivePlanUpdate(tuple(steps)))

        restore_plan = _bind_plan_observer(client, turn.tool_gate, observed_plan, on_plan)

        async def _run_thread(*, with_effort: bool):
            # 失败的那次可能已经把思考强度写进原线程。重试另开线程，配置里也不再带这个字段。
            if not with_effort:
                turn.thread_config.pop("model_reasoning_effort", None)
            started = await codex._client.thread_start(_thread_start_payload(turn))
            thread = AsyncThread(codex, started.thread.id)
            options: dict[str, Any] = {
                "approval_mode": ApprovalMode.deny_all,
                "sandbox": Sandbox.read_only,
                "summary": ReasoningSummary(root="none"),
            }
            if with_effort:
                options["effort"] = ReasoningEffort.medium

            async def _await_turn():
                if turn.live_text is None:
                    return await thread.run(inputs, **options)
                handle = await thread.turn(inputs, **options)
                return await _collect_live_turn(handle, turn)

            return await _run_codex_until_interrupt(_await_turn(), turn)

        try:
            try:
                result = await _run_thread(with_effort=True)
            except CodexTurnInterrupted:
                raise
            except CodexTurnWaiting:
                raise
            except OrganizationChoiceRequired:
                raise
            except Exception as exc:
                if organization:
                    raise organization[-1] from None
                if waiting:
                    raise waiting[-1] from None
                if not _effort_rejected(exc):
                    raise
                result = await _run_thread(with_effort=False)
        finally:
            restore_plan()
            # 超时会取消这一轮。退出上下文时的 close 自己也在 await，取消会把它打断，进程就停不掉。
            close = getattr(codex, "close", None)
            if close is not None:
                await asyncio.shield(close())
    if organization:
        raise organization[-1]
    return _apply_observed_plan(_outcome_from_result(result), observed_plan)


async def _collect_live_turn(handle: Any, turn: PreparedCodexTurn) -> Any:
    from openai_codex._run import _collect_async_turn_result

    live = LiveAnswer(turn.live_text)

    async def tapped():
        async for event in handle.stream():
            if getattr(event, "method", "") == "item/agentMessage/delta":
                delta = getattr(getattr(event, "payload", None), "delta", "")
                if isinstance(delta, str):
                    live.push(delta)
            yield event

    try:
        return await _collect_async_turn_result(tapped(), turn_id=handle.id)
    finally:
        live.flush()


async def _run_codex_until_interrupt(
    awaitable: Awaitable[Any],
    turn: PreparedCodexTurn,
    *,
    interval: float = 0.5,
) -> Any:
    if not turn.execution_id:
        return await awaitable
    checker = turn.interrupt_checker or is_interrupt_requested_async
    task = asyncio.create_task(awaitable)
    try:
        while True:
            done, _pending = await asyncio.wait({task}, timeout=interval)
            if task in done:
                return task.result()
            if await checker(turn.execution_id):
                task.cancel()
                raise CodexTurnInterrupted()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def _effort_rejected(exc: BaseException) -> bool:
    text = str(exc).lower()
    return "reasoning" in text and ("effort" in text or "unsupported" in text)


def _thread_start_payload(turn: PreparedCodexTurn) -> dict[str, Any]:
    from openai_codex.generated.v2_all import AskForApproval, AskForApprovalValue, SandboxMode, ThreadStartParams

    params = ThreadStartParams(
        approval_policy=AskForApproval(root=AskForApprovalValue.never),
        sandbox=SandboxMode.read_only,
        cwd=turn.cwd,
        developer_instructions=turn.developer_instructions,
        ephemeral=True,
        model=turn.model,
        model_provider=PROVIDER_NAME,
        config=turn.thread_config,
    )
    payload = params.model_dump(by_alias=True, exclude_none=True, mode="json")
    payload["dynamicTools"] = turn.dynamic_tools
    return payload


def _content_item_text(item: Any) -> str:
    text = getattr(item, "text", None)
    if text:
        return str(text)
    root = getattr(item, "root", None)
    if root is not None and root is not item:
        nested = getattr(root, "text", None)
        if nested:
            return str(nested)
    return ""


def _outcome_from_result(result: Any) -> CodexTurnOutcome:
    usage = getattr(result, "usage", None)
    total = getattr(usage, "total", None) if usage is not None else None
    prompt = int(getattr(total, "input_tokens", 0) or 0) if total is not None else 0
    completion = int(getattr(total, "output_tokens", 0) or 0) if total is not None else 0
    plan_steps: list[CodexPlanStep] = []
    tool_calls: list[CodexToolCall] = []
    for item in getattr(result, "items", None) or []:
        thread_item = item.root if hasattr(item, "root") else item
        item_type = str(getattr(thread_item, "type", "") or "")
        if item_type == "plan":
            for line in str(getattr(thread_item, "text", "") or "").splitlines():
                title = line.strip()
                if title:
                    plan_steps.append(CodexPlanStep(step_index=len(plan_steps), title=title))
            continue
        if item_type == "dynamicToolCall":
            arguments = getattr(thread_item, "arguments", None) or {}
            if not isinstance(arguments, dict):
                arguments = {"input": arguments}
            content_items = getattr(thread_item, "content_items", None) or []
            result_text = _content_item_text(content_items[0]) if content_items else ""
            tool_calls.append(
                CodexToolCall(
                    call_id=str(getattr(thread_item, "id", "") or uuid.uuid4()),
                    name=str(getattr(thread_item, "tool", "") or ""),
                    arguments=arguments,
                    result=result_text,
                )
            )
    return CodexTurnOutcome(
        text=str(getattr(result, "final_response", "") or ""),
        prompt_tokens=prompt,
        completion_tokens=completion,
        plan_steps=plan_steps,
        tool_calls=tool_calls,
    )
