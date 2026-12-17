import json
import re
import time

from asgiref.sync import sync_to_async

from apps.core.logger import opspilot_logger as logger
from apps.core.logger import safe_exception_info
from apps.opspilot.metis.llm.agent.codex_skill import retired_skill_message, user_facing_provider_error
from apps.opspilot.metis.llm.chain.entity import is_ephemeral_agui_custom_event
from apps.opspilot.metis.llm.common.token_usage import TokenUsageAccumulator
from apps.opspilot.models import LLMModel
from apps.opspilot.services.chat_service import chat_service
from apps.opspilot.services.conversation_skill_package import conversation_skill_package_reply
from apps.opspilot.services.wiki.active_generation_query_service import ActiveGenerationReadError
from apps.opspilot.services.wiki.wiki_budget_service import WikiBudgetExceeded
from apps.opspilot.utils import stream_common
from apps.opspilot.utils.agent_factory import create_agent_instance, create_sse_response_headers
from apps.opspilot.utils.bot_utils import insert_skill_log
from apps.opspilot.utils.run_locale import reset_run_locale, set_run_locale
from apps.opspilot.utils.stream_common import OpspilotEventStream


def create_error_stream_response(error_message):
    """
    创建错误的流式响应，用于在流式模式下返回错误信息。

    放在此处而非 LLMViewSet 上，避免仅为使用该静态辅助方法就被迫导入整个
    LLMViewSet（及其大量依赖）。LLMViewSet 仍保留同名静态方法委托到此函数。
    """
    from apps.opspilot.utils.stream_common import make_sse_error_response

    return make_sse_error_response(error_message)


def generate_stream_error(message):
    """通用的流式错误生成函数"""

    async def generator():
        error_chunk = {
            "choices": [{"delta": {"content": message}, "index": 0, "finish_reason": "stop"}],
            "id": "error",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
        }
        yield f"data: {json.dumps(error_chunk)}\n\n"

    # 直接使用异步生成器
    response = OpspilotEventStream(generator(), content_type="text/event-stream")
    # 添加必要的头信息以防止缓冲
    response["Cache-Control"] = "no-cache"
    response["X-Accel-Buffering"] = "no"
    return response


# --- think 标签解析共享逻辑（F056）---
# 实现已抽取至 apps.opspilot.utils.stream_common，供本模块（OpenAI chunk 协议）
# 与 agui_chat（AGUI 协议）共用。此处保留原私有名作为薄别名，以兼容历史导入
# （agui_chat 仍从本模块导入 _process_think_content / _split_think_content）。
_process_think_buffer = stream_common.process_think_buffer
_process_think_content = stream_common.process_think_content
_split_think_content = stream_common.split_think_content


def _openai_usage(prompt_tokens: int = 0, completion_tokens: int = 0) -> dict:
    prompt = max(int(prompt_tokens or 0), 0)
    completion = max(int(completion_tokens or 0), 0)
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
        "completion_tokens_details": {
            "reasoning_tokens": 0,
            "accepted_prediction_tokens": 0,
            "rejected_prediction_tokens": 0,
        },
    }


def _usage_from_accumulator(accumulator: TokenUsageAccumulator) -> dict:
    return _openai_usage(accumulator.prompt_tokens, accumulator.completion_tokens)


def _create_stream_chunk(content, skill_name, finish_reason=None):
    """创建流式响应块"""
    return {
        "choices": [{"delta": {"content": content}, "index": 0, "finish_reason": finish_reason}],
        "id": skill_name,
        "object": "chat.completion.chunk",
        "created": int(time.time()),
    }


def _create_error_chunk(error_message, skill_name):
    """创建错误响应块"""
    return {
        "choices": [{"delta": {"content": error_message}, "index": 0, "finish_reason": "stop"}],
        "id": skill_name,
        "object": "chat.completion.chunk",
        "created": int(time.time()),
    }


def _generate_agent_stream(graph, request, skill_name, show_think):
    """生成 Agent 流式数据（异步生成器）"""
    accumulator = TokenUsageAccumulator()
    accumulated_content = ""
    think_buffer = ""
    in_think_block = False
    is_first_content = True
    has_think_tags = True
    collected_custom_events = []

    async def run_stream():
        """异步运行流式处理"""
        nonlocal accumulated_content, think_buffer, in_think_block, is_first_content, has_think_tags

        try:
            # 使用 agui_stream 获取所有事件类型（包括 CUSTOM 事件）
            async for sse_line in graph.agui_stream(request, token_usage_accumulator=accumulator):
                # 注释帧只给代理续命。OpenAI 客户端按规范忽略它，补全 JSON 不变。
                if sse_line.startswith(":"):
                    yield sse_line
                    continue
                if not sse_line.startswith("data: "):
                    continue
                try:
                    event_data = json.loads(sse_line[6:].strip())
                except (json.JSONDecodeError, ValueError):
                    continue

                event_type = event_data.get("type", "")

                # 收集 CUSTOM 事件（如 browser_step_progress）
                if event_type == "CUSTOM":
                    if is_ephemeral_agui_custom_event(event_data):
                        continue
                    collected_custom_events.append(event_data)
                    continue

                if event_type == "RUN_ERROR":
                    error_text = str(event_data.get("message") or "")
                    if error_text:
                        accumulated_content += error_text
                        stream_chunk = _create_stream_chunk(error_text, skill_name)
                        yield f"data: {json.dumps(stream_chunk, ensure_ascii=False)}\n\n"
                    continue

                # 只处理 TEXT_MESSAGE_CONTENT 事件
                if event_type != "TEXT_MESSAGE_CONTENT":
                    continue

                content_chunk = event_data.get("delta", "")
                if content_chunk:
                    accumulated_content += content_chunk

                    (
                        output_content,
                        think_buffer,
                        in_think_block,
                        is_first_content,
                        has_think_tags,
                    ) = _process_think_content(
                        content_chunk,
                        think_buffer,
                        in_think_block,
                        is_first_content,
                        show_think,
                        has_think_tags,
                    )

                    if output_content:
                        stream_chunk = _create_stream_chunk(output_content, skill_name)
                        yield f"data: {json.dumps(stream_chunk)}\n\n"

            # 处理剩余缓冲区内容
            if not show_think and not in_think_block and think_buffer:
                stream_chunk = _create_stream_chunk(think_buffer, skill_name)
                yield f"data: {json.dumps(stream_chunk)}\n\n"

            # 发送完成标志。用量只放在这一块，和同步补全同一形状。
            usage = _usage_from_accumulator(accumulator)
            final_chunk = _create_stream_chunk("", skill_name, "stop")
            final_chunk["usage"] = usage
            yield f"data: {json.dumps(final_chunk)}\n\n"

            # 输出收集的 CUSTOM 事件（供 engine.py 的 _extract_browser_steps 使用）
            for custom_event in collected_custom_events:
                yield f"data: {json.dumps(custom_event)}\n\n"

            # 返回统计信息
            yield ("STATS", accumulated_content, usage)

        except Exception as e:
            logger.error(
                "event=openai_stream_failed failed_stage=agent_stream error_type=%s",
                type(e).__name__,
                exc_info=safe_exception_info(e),
            )

            # 使用公共方法提取友好的错误信息
            error_msg = user_facing_provider_error(e)

            error_chunk = _create_error_chunk(error_msg, skill_name)
            yield f"data: {json.dumps(error_chunk, ensure_ascii=False)}\n\n"
            yield ("STATS", "", _openai_usage())

    # 直接返回异步生成器
    return run_stream()


def _log_and_update_tokens_sync(final_stats, skill_name, skill_id, current_ip, kwargs, user_message, show_think, history_log=None):
    """
    同步记录日志和更新 token 统计。

    此函数在流结束后调用，不会阻塞流式响应。
    失败时记录错误日志但不抛出异常，确保不影响已发送的响应。
    """
    try:
        # 处理最终内容
        final_content = final_stats["content"]
        if not show_think:
            final_content = re.sub(r"<think>.*?</think>", "", final_content, flags=re.DOTALL).strip()

        # 记录日志
        log_data = {
            "id": skill_name,
            "object": "chat.completion",
            "created": int(time.time()),
            "model": skill_name,
            "usage": final_stats.get("usage") or _openai_usage(),
            "choices": [
                {
                    "message": {"role": "assistant", "content": final_content},
                    "finish_reason": "stop",
                    "index": 0,
                }
            ],
        }
        if history_log:
            history_log.conversation = final_content
            history_log.save()
        if current_ip:
            insert_skill_log(current_ip, skill_id, log_data, kwargs, user_message=user_message)

    except Exception as exc:
        logger.error(
            "event=sse_persistence_failed skill_name=%s skill_id=%s failed_stage=persistence error_type=%s",
            skill_name,
            skill_id,
            type(exc).__name__,
            exc_info=safe_exception_info(exc),
        )


def stream_chat(params, skill_name, kwargs, current_ip, user_message, skill_id=None, history_log=None):
    """流式聊天接口 - 返回 StreamingHttpResponse"""
    # 直接使用异步生成器，不需要额外包装
    response = OpspilotEventStream(
        create_stream_generator(params, skill_name, kwargs, current_ip, user_message, skill_id, history_log), content_type="text/event-stream"
    )

    # 使用公共的 SSE 响应头
    for key, value in create_sse_response_headers().items():
        response[key] = value

    return response


def _retired_stream_reply(params) -> str | None:
    model_id = (params or {}).get("llm_model")
    if not model_id:
        return None
    return retired_skill_message(LLMModel.objects.get(id=model_id))


def _prepare_stream_prerequisites(params):
    """同步准备工作：取模型、格式化 chat_server 参数（F044）。

    抽成独立函数以便在生成器内经 sync_to_async 调用，让这些阻塞型 DB/格式化
    工作发生在首个 flush 之后，改善 TTFB。返回的内容/形状与此前完全一致。
    """
    llm_model = LLMModel.objects.get(id=params["llm_model"])
    skill_type = params.get("skill_type")
    params.pop("group", 0)
    chat_kwargs, doc_map, title_map = chat_service.format_chat_server_kwargs(params, llm_model)
    return skill_type, chat_kwargs


def create_stream_generator(params, skill_name, kwargs, current_ip, user_message, skill_id=None, history_log=None):
    """创建流式生成器 - 返回异步生成器供内部或外部使用"""
    show_think = params.get("show_think", False)  # 使用 get 而不是 pop，保留值给 format_chat_server_kwargs

    # 用于存储最终统计信息的共享变量
    final_stats = {"content": ""}

    async def generate_stream():
        locale = params.get("locale") or (kwargs or {}).get("locale") or "en"
        token = set_run_locale(locale)
        try:
            committed = await sync_to_async(conversation_skill_package_reply, thread_sensitive=True)(params)
            if committed:
                yield f"data: {json.dumps(_create_stream_chunk(committed, skill_name), ensure_ascii=False)}\n\n"
                yield f"data: {json.dumps(_create_stream_chunk('', skill_name, 'stop'), ensure_ascii=False)}\n\n"
                final_stats["content"] = committed
                _log_and_update_tokens_sync(final_stats, skill_name, skill_id, current_ip, kwargs, user_message, show_think, history_log)
                return
            retired = await sync_to_async(_retired_stream_reply, thread_sensitive=True)(params)
            if retired:
                yield f"data: {json.dumps(_create_stream_chunk(retired, skill_name), ensure_ascii=False)}\n\n"
                yield f"data: {json.dumps(_create_stream_chunk('', skill_name, 'stop'), ensure_ascii=False)}\n\n"
                final_stats["content"] = retired
                _log_and_update_tokens_sync(final_stats, skill_name, skill_id, current_ip, kwargs, user_message, show_think, history_log)
                return
            # F044: 将同步前置工作（取模型 / 格式化参数 / 创建 Agent 实例）移入生成器内，
            # 经 sync_to_async 执行，避免在首个 flush 前阻塞请求线程，改善 TTFB。
            skill_type, chat_kwargs = await sync_to_async(_prepare_stream_prerequisites, thread_sensitive=True)(params)

            # 创建对应的 Agent 实例和请求对象
            graph, request = await sync_to_async(create_agent_instance, thread_sensitive=True)(skill_type, chat_kwargs)

            # 使用直接调用 agent 方法生成流
            stream_gen = _generate_agent_stream(graph, request, skill_name, show_think)

            async for chunk in stream_gen:
                if isinstance(chunk, tuple) and chunk[0] == "STATS":
                    # 收集统计信息
                    final_stats["content"] = chunk[1]
                    if len(chunk) > 2 and isinstance(chunk[2], dict):
                        final_stats["usage"] = chunk[2]

                    # 流已结束，同步执行持久化（不会阻塞流式响应）
                    # 注意：STATS 事件是流的最后一个事件，此时客户端已收到所有数据
                    if final_stats["content"]:
                        _log_and_update_tokens_sync(final_stats, skill_name, skill_id, current_ip, kwargs, user_message, show_think, history_log)
                else:
                    # 发送流式数据
                    yield chunk

        except (WikiBudgetExceeded, ActiveGenerationReadError) as e:
            logger.warning(
                "Wiki stream request rejected: code=%s details=%s",
                e.code,
                e.details,
            )
            error_chunk = _create_error_chunk(str(e), skill_name)
            error_chunk["error_code"] = e.code
            error_chunk["error_details"] = e.details
            yield f"data: {json.dumps(error_chunk, ensure_ascii=False)}\n\n"
        except Exception as e:
            logger.error(
                "event=openai_stream_failed failed_stage=stream_setup error_type=%s",
                type(e).__name__,
                exc_info=safe_exception_info(e),
            )
            error_chunk = _create_error_chunk(user_facing_provider_error(e), skill_name)
            yield f"data: {json.dumps(error_chunk, ensure_ascii=False)}\n\n"
        finally:
            reset_run_locale(token)

    return generate_stream()
