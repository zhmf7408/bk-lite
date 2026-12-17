from typing import Annotated, Any, Dict

from pydantic import Field

from apps.opspilot.metis.llm.common.tool_shell import RunnableConfig, tool
from apps.opspilot.metis.llm.tools.cmdb.utils import call_cmdb_params, wrap_error

_SEARCH = "在当前用户可见实例的标量属性值里做包含匹配。" "不是模型 ID，不是实例 UUID，也不是 SQL。" "默认不区分大小写。中文不会匹配英文属性值。"
_CASE = "为 true 时区分大小写，仍然是包含匹配，不是整值相等。默认 false。"
_MODEL = "模型 ID，不是实例名，也不是实例 UUID。"


@tool(description="跨模型全文检索 CMDB 实例。search 的匹配范围写在参数说明里。")
def cmdb_fulltext_search(
    search: Annotated[str, Field(description=_SEARCH)],
    case_sensitive: Annotated[bool, Field(description=_CASE)] = False,
    config: RunnableConfig = None,
) -> Dict[str, Any]:
    if not search:
        return wrap_error("search is required")
    return call_cmdb_params("fulltext_search", config, search=search, case_sensitive=case_sensitive)


@tool(description="跨模型全文检索统计。search 的匹配范围写在参数说明里。")
def cmdb_fulltext_search_stats(
    search: Annotated[str, Field(description=_SEARCH)],
    case_sensitive: Annotated[bool, Field(description=_CASE)] = False,
    config: RunnableConfig = None,
) -> Dict[str, Any]:
    if not search:
        return wrap_error("search is required")
    return call_cmdb_params("fulltext_search_stats", config, search=search, case_sensitive=case_sensitive)


@tool(description="按模型全文检索 CMDB 实例。search 和 model_id 的匹配范围写在参数说明里。")
def cmdb_fulltext_search_by_model(
    search: Annotated[str, Field(description=_SEARCH)],
    model_id: Annotated[str, Field(description=_MODEL)],
    page: int = 1,
    page_size: int = 10,
    case_sensitive: Annotated[bool, Field(description=_CASE)] = False,
    config: RunnableConfig = None,
) -> Dict[str, Any]:
    if not search:
        return wrap_error("search is required")
    if not model_id:
        return wrap_error("model_id is required")
    return call_cmdb_params(
        "fulltext_search_by_model",
        config,
        search=search,
        model_id=model_id,
        page=int(page),
        page_size=int(page_size),
        case_sensitive=case_sensitive,
    )
