"""筛选参数要写明一个值匹配什么。填错才会被认成参数问题，而不是没数据。"""

from apps.opspilot.metis.llm.agent.codex_skill import TOOL_RESULT_LINE
from apps.opspilot.metis.llm.agent.tool_execution_planner import _MONITOR_CATALOG_HINT
from apps.opspilot.metis.llm.chain.deepagent_assembly import DeepAgentAssemblyMixin
from apps.opspilot.metis.llm.common.empty_result import EMPTY_RESULT_RULE
from apps.opspilot.metis.llm.tools.cmdb.search import cmdb_fulltext_search, cmdb_fulltext_search_by_model
from apps.opspilot.metis.llm.tools.elasticsearch.search import es_count, es_search
from apps.opspilot.metis.llm.tools.monitor.alerts import monitor_list_active_alerts, monitor_query_alert_segments
from apps.opspilot.metis.llm.tools.monitor.metrics import _EMPTY_SERIES_HINT
from apps.opspilot.metis.llm.tools.mysql.dynamic import execute_safe_select as mysql_select
from apps.opspilot.metis.llm.tools.mysql.dynamic import search_tables_by_keyword as mysql_search
from apps.opspilot.metis.llm.tools.oracle.dynamic_queries import execute_safe_select as oracle_select
from apps.opspilot.metis.llm.tools.oracle.dynamic_queries import search_tables_by_keyword as oracle_search
from apps.opspilot.metis.llm.tools.redis.server_management import redis_scan_keys
from apps.opspilot.metis.llm.tools.redis.string import redis_get


def _description(tool, name: str) -> str:
    return tool.args_schema.model_json_schema()["properties"][name]["description"]


def test_empty_result_rule_is_the_only_wording():
    guidance = DeepAgentAssemblyMixin._planned_tool_step_guidance()
    assert EMPTY_RESULT_RULE in TOOL_RESULT_LINE
    assert EMPTY_RESULT_RULE in _MONITOR_CATALOG_HINT
    assert EMPTY_RESULT_RULE in guidance
    assert _EMPTY_SERIES_HINT == EMPTY_RESULT_RULE
    assert "不是参数错误" not in EMPTY_RESULT_RULE


def test_filter_parameters_say_what_a_value_matches():
    assert "标量属性值" in _description(cmdb_fulltext_search, "search")
    assert "不是整值相等" in _description(cmdb_fulltext_search, "case_sensitive")
    assert "模型 ID" in _description(cmdb_fulltext_search_by_model, "model_id")
    assert "不是单个词" in _description(es_search, "query")
    assert "Query DSL" in _description(es_count, "query")
    assert "info" in _description(monitor_list_active_alerts, "level")
    assert "inst_uuid" in _description(monitor_list_active_alerts, "instance_ids")
    assert "new" in _description(monitor_query_alert_segments, "status")
    assert "alert、no_data" in _description(monitor_query_alert_segments, "alert_type")
    assert "只读 SELECT" in _description(mysql_select, "query")
    assert "不匹配表里的数据行" in _description(mysql_search, "keyword")
    assert "转成大写" in _description(oracle_search, "keyword")
    assert "只读 SELECT" in _description(oracle_select, "sql")
    assert "不是通配" in _description(redis_get, "key")
    assert "Redis glob" in _description(redis_scan_keys, "pattern")
