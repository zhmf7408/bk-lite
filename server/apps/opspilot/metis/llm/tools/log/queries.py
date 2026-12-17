import re
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, Dict, List, Optional, Tuple

from pydantic import Field

from apps.core.utils.time_util import format_rfc3339_utc
from apps.opspilot.metis.llm.common.tool_shell import RunnableConfig, tool
from apps.opspilot.metis.llm.tools.log.utils import call_log_rpc, wrap_error
from apps.opspilot.metis.llm.tools.search_terms import SEARCH_NOTE, resolve_search_terms, user_message_from_config
from apps.opspilot.metis.llm.tools.user_clock import parse_user_wall_time, timezone_name_from_config

_TIME_FORMAT_ERROR = (
    "start 和 end 要是绝对时间，或 now、now-30m 这种相对时间。"
    "例如 2026-10-22 14:28:00、2026-10-22T06:28:00Z、now-30m。"
    "没写时区的绝对时间按当前用户时区理解。"
    "格式不对时改成上述形式再查，不要去掉 start 和 end。"
)
_PAGE_FULL = "返回条数已经达到 limit。这只是一页，不是该时间范围内的全部日志，不能据此判断服务分布。要分布就加大 limit 后重查这同一个时间范围，不要去掉 start 和 end。"
_NOW_OFFSET = re.compile(
    r"^now(?:\s*-\s*(\d+)\s*(minutes?|mins?|min|m|hours?|hrs?|hr|h|seconds?|secs?|sec|s|days?|day|d|分钟|小时|秒钟|秒|天))?$",
    re.IGNORECASE,
)
_LOOKBACK = re.compile(
    r"(?:最近|近|过去|last|past)\s*(\d+)\s*(分钟|小时|秒钟|秒|天|minutes?|mins?|hours?|hrs?|seconds?|secs?|days?)",
    re.IGNORECASE,
)
_HALF_HOUR = re.compile(r"半个?小时")
_KEYWORD = (
    "只在 message 正文上做包含匹配，多个词是或关系。"
    "这里不能筛级别或状态。问错误日志时，正文里的词是「错误」就传「错误」。"
    "只有正文里真有英文单词 error 时才传 error。error 不会匹配 level 字段，也不会匹配中文「错误」。"
    "这个词必须原样出现在用户原话里。状态、时间和查询口头语不要传。"
)
_QUERY = "LogsQL，按原文执行，不会自动改写。" "单独一个词只匹配正文。要按级别筛选必须写 level:ERROR 这种字段条件。" "单词 error 匹配不到 level 为 ERROR 的记录，也匹配不到正文里的「错误」。"
_START = (
    "与 end 成对。绝对时间如 2026-10-22 14:28:00 或 2026-10-22T06:28:00Z，也可以是 now、now-30m。"
    "没写时区的绝对时间按当前用户时区理解。格式不被接受时改成上述形式，不要删掉 start 和 end。"
    "用户原话写了最近 N 分钟或小时而省略本参数时，按原话窗口查，不回退到 24 小时。"
)
_END = "与 start 成对，格式和 start 相同。now 表示当前时刻。"
_LIMIT = "最多返回的条数。返回条数达到这个值时只是一页，不是该时间范围内的全部日志，不能据此判断分布。"
_GROUPS = "可选。只查这些日志分组，编号来自 log_list_groups。空着表示当前用户可访问的全部分组。"


def _offset(amount: int, unit: str) -> timedelta:
    normalized = unit.lower()
    if normalized in {"m", "min", "mins", "minute", "minutes", "分钟"}:
        return timedelta(minutes=amount)
    if normalized in {"h", "hr", "hrs", "hour", "hours", "小时"}:
        return timedelta(hours=amount)
    if normalized in {"s", "sec", "secs", "second", "seconds", "秒", "秒钟"}:
        return timedelta(seconds=amount)
    return timedelta(days=amount)


def _parse_log_bound(value: Optional[str], tz_name: str | None, now: datetime) -> datetime:
    text = str(value or "").strip()
    match = _NOW_OFFSET.fullmatch(text)
    if match is None:
        return parse_user_wall_time(value, tz_name)
    amount = match.group(1)
    if not amount:
        return now
    return now - _offset(int(amount), match.group(2))


def _window_from_message(user_message: str) -> Optional[timedelta]:
    match = _LOOKBACK.search(str(user_message or ""))
    if match:
        amount = int(match.group(1))
        if amount >= 1:
            return _offset(amount, match.group(2))
    if _HALF_HOUR.search(str(user_message or "")):
        return timedelta(minutes=30)
    return None


def _resolve_log_time_range(
    start: Optional[str],
    end: Optional[str],
    tz_name: str | None = None,
    user_message: str = "",
) -> Tuple[Optional[List[str]], Optional[Dict[str, Any]]]:
    has_start = bool(str(start or "").strip())
    has_end = bool(str(end or "").strip())
    if has_start != has_end:
        return None, wrap_error("start and end must be provided together")
    now = datetime.now(timezone.utc)
    if has_start and has_end:
        try:
            start_at = _parse_log_bound(start, tz_name, now)
            end_at = _parse_log_bound(end, tz_name, now)
        except ValueError:
            return None, wrap_error(_TIME_FORMAT_ERROR)
        return [format_rfc3339_utc(start_at), format_rfc3339_utc(end_at)], None
    window = _window_from_message(user_message)
    start_at = now - (window if window is not None else timedelta(hours=24))
    return [format_rfc3339_utc(start_at), format_rfc3339_utc(now)], None


def _note_full_page(result: Dict[str, Any], limit: Any) -> Dict[str, Any]:
    if not isinstance(result, dict) or not result.get("success"):
        return result
    try:
        cap = int(limit)
    except (TypeError, ValueError):
        return result
    data = result.get("data")
    if cap >= 1 and isinstance(data, list) and len(data) >= cap:
        result["page_note"] = _PAGE_FULL
    return result


@tool(description="列出当前用户可访问的日志分组，后续查询可按分组收窄。")
def log_list_groups(
    config: RunnableConfig = None,
) -> Dict[str, Any]:
    return call_log_rpc("list_log_groups", config)


@tool(
    description=(
        "日志检索：按关键词查询日志中心的原始记录。关键字只取正文内容，并在 message 上做或匹配。"
        "中文正文必须用 keyword 传入，并且这个词要原样出现在用户原话里。状态、时间和查询口头语不要传，中英文都一样。"
        "问句里的普通英文单词和输出格式不会变成关键字。主机名、IP、指标名可以。"
        "error 只在用户原话里有这个英文单词时才传，而且只匹配正文，不匹配 level。"
        "服务端不会从整句里再拆中文关键字。"
        "start 和 end 必须成对出现。可以是绝对时间，也可以是 now 或 now-30m。"
        "没写时区的绝对时间按当前用户时区理解，例如 2026-10-22 14:28:00；"
        "写了 Z 或 ±HH:MM 则按该偏移。"
        "格式不对时改成上述形式再查，不要去掉 start 和 end。"
        "用户原话写了最近 N 分钟或小时，而这两个参数被省略时，按原话窗口查，不回退到 24 小时。"
        "原话没有窗口且两个参数都省略时，才查近 24 小时。"
        "各参数的匹配范围写在参数说明里。不要自己拼接关键字，不要手写查询语句。"
    )
)
def log_search_structured(
    keyword: Annotated[Optional[str], Field(description=_KEYWORD)] = None,
    start: Annotated[Optional[str], Field(description=_START)] = None,
    end: Annotated[Optional[str], Field(description=_END)] = None,
    log_group_ids: Annotated[Optional[List[str]], Field(description=_GROUPS)] = None,
    limit: Annotated[int, Field(description=_LIMIT)] = 10,
    config: RunnableConfig = None,
) -> Dict[str, Any]:
    user_message = user_message_from_config(config)
    time_range, error = _resolve_log_time_range(start, end, timezone_name_from_config(config), user_message)
    if error:
        return error
    terms = resolve_search_terms(user_message, keyword)
    query_data = {
        "keywords": terms,
        "time_range": time_range,
        "limit": limit,
        "log_group_ids": log_group_ids or [],
    }
    result = call_log_rpc("search_structured", config, query_data=query_data)
    if isinstance(result, dict) and result.get("success"):
        result["searched_keywords"] = terms
        result["search_note"] = SEARCH_NOTE
    return _note_full_page(result, limit)


@tool(
    description=(
        "日志检索：在日志中心执行原生 LogsQL 查询。"
        "start 和 end 必须成对出现，可以是绝对时间，也可以是 now 或 now-30m。"
        "没写时区的绝对时间按当前用户时区理解，例如 2026-10-22 14:28:00；写了 Z 或 ±HH:MM 则按该偏移。"
        "格式不对时改成上述形式再查，不要去掉 start 和 end。"
        "用户原话写了最近 N 分钟或小时，而这两个参数被省略时，按原话窗口查，不回退到 24 小时。"
        "各参数的匹配范围写在参数说明里。权限仍按调用方日志分组过滤。"
    )
)
def log_search_raw(
    query: Annotated[str, Field(description=_QUERY)],
    start: Annotated[Optional[str], Field(description=_START)] = None,
    end: Annotated[Optional[str], Field(description=_END)] = None,
    limit: Annotated[int, Field(description=_LIMIT)] = 10,
    log_group_ids: Annotated[Optional[List[str]], Field(description=_GROUPS)] = None,
    config: RunnableConfig = None,
) -> Dict[str, Any]:
    if not query:
        return wrap_error("query is required")
    time_range, error = _resolve_log_time_range(
        start,
        end,
        timezone_name_from_config(config),
        user_message_from_config(config),
    )
    if error:
        return error
    query_data = {
        "query": query,
        "time_range": time_range,
        "limit": limit,
        "log_group_ids": log_group_ids or [],
    }
    return _note_full_page(call_log_rpc("search_structured", config, query_data=query_data), limit)


for _lookup in (log_list_groups, log_search_structured, log_search_raw):
    _lookup.metadata = {"readOnlyHint": True}
