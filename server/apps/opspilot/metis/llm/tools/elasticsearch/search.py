from typing import Annotated, Optional

from pydantic import Field

from apps.opspilot.metis.llm.common.tool_shell import RunnableConfig, tool
from apps.opspilot.metis.llm.tools.elasticsearch.connection import get_es_client
from apps.opspilot.metis.llm.tools.elasticsearch.utils import build_error_response, build_success_response

_INDEX = "索引名，来自 es_list_indices 或 es_cat_indices，按原文使用。"
_QUERY = "Elasticsearch Query DSL 对象，原样作为 body.query。" "不是单个词，也不是 LogsQL。" "字段名必须是该 index 的字段。合法 DSL 且命中为空就是没有文档。"


@tool()
def es_search(
    index: Annotated[str, Field(description=_INDEX)],
    query: Annotated[dict, Field(description=_QUERY)],
    size: int = 10,
    from_: int = 0,
    config: RunnableConfig = None,
    instance_name: str = None,
    instance_id: str = None,
):
    """在指定索引上执行 Elasticsearch Query DSL。query 的匹配范围写在参数说明里。"""
    try:
        client = get_es_client(config=config, instance_name=instance_name, instance_id=instance_id)
        response = client.search(index=index, body={"query": query}, size=size, from_=from_)
        hits = response.get("hits", {})
        total = hits.get("total", {})
        total_value = total.get("value") if isinstance(total, dict) else total
        return build_success_response(
            {
                "took": response.get("took"),
                "timed_out": response.get("timed_out"),
                "total": total_value,
                "hits": hits.get("hits", []),
                "aggregations": response.get("aggregations"),
            },
            index=index,
        )
    except Exception as e:
        return build_error_response(e)


@tool()
def es_count(
    index: Annotated[str, Field(description=_INDEX)],
    query: Annotated[Optional[dict], Field(description="省略时统计该 index 的全部文档。传入时与 es_search 的 query 相同，是 Query DSL 对象。")] = None,
    config: RunnableConfig = None,
    instance_name: str = None,
    instance_id: str = None,
):
    """统计满足条件的文档数量。query 的匹配范围写在参数说明里。"""
    try:
        client = get_es_client(config=config, instance_name=instance_name, instance_id=instance_id)
        return build_success_response(client.count(index=index, body={"query": query or {"match_all": {}}}), index=index)
    except Exception as e:
        return build_error_response(e)


@tool()
def es_validate_query(
    index: Annotated[str, Field(description=_INDEX)],
    query: Annotated[dict, Field(description=_QUERY)],
    explain: bool = False,
    config: RunnableConfig = None,
    instance_name: str = None,
    instance_id: str = None,
):
    """校验 Elasticsearch Query DSL 是否合法。query 的匹配范围写在参数说明里。"""
    try:
        client = get_es_client(config=config, instance_name=instance_name, instance_id=instance_id)
        return build_success_response(client.indices.validate_query(index=index, body={"query": query}, explain=explain), index=index)
    except Exception as e:
        return build_error_response(e)


@tool()
def es_multi_search(searches: list[dict], config: RunnableConfig = None, instance_name: str = None, instance_id: str = None):
    """执行 Elasticsearch msearch。"""
    try:
        client = get_es_client(config=config, instance_name=instance_name, instance_id=instance_id)
        return build_success_response(client.msearch(body=searches))
    except Exception as e:
        return build_error_response(e)


@tool()
def es_explain(
    index: Annotated[str, Field(description=_INDEX)],
    doc_id: str,
    query: Annotated[dict, Field(description=_QUERY)],
    config: RunnableConfig = None,
    instance_name: str = None,
    instance_id: str = None,
):
    """解释指定文档为何匹配 Query DSL。query 的匹配范围写在参数说明里。"""
    try:
        client = get_es_client(config=config, instance_name=instance_name, instance_id=instance_id)
        return build_success_response(client.explain(index=index, id=doc_id, body={"query": query}), index=index, doc_id=doc_id)
    except Exception as e:
        return build_error_response(e)


@tool()
def es_search_template(
    index: str, source: dict, params: dict = None, config: RunnableConfig = None, instance_name: str = None, instance_id: str = None
):
    """执行 Elasticsearch search template。"""
    try:
        client = get_es_client(config=config, instance_name=instance_name, instance_id=instance_id)
        return build_success_response(client.search_template(index=index, body={"source": source, "params": params or {}}), index=index)
    except Exception as e:
        return build_error_response(e)


@tool()
def es_knn_search(index: str, knn: dict, source: list[str] = None, config: RunnableConfig = None, instance_name: str = None, instance_id: str = None):
    """执行 Elasticsearch kNN 搜索。"""
    try:
        client = get_es_client(config=config, instance_name=instance_name, instance_id=instance_id)
        return build_success_response(client.search(index=index, body={"knn": knn, "_source": source or True}), index=index)
    except Exception as e:
        return build_error_response(e)
