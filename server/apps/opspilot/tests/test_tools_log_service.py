"""Log LLM tools: NATS RPC wrappers with caller_identity."""

from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from apps.opspilot.metis.llm.tools.log import log_list_groups, log_search_raw, log_search_structured


@pytest.fixture(autouse=True)
def _skip_db_cleanup_on_tool_invoke(mocker):
    mocker.patch("apps.opspilot.utils.db_cleanup.close_old_connections")


CALLER_IDENTITY = {
    "username": "alice",
    "domain": "tenant-a.com",
    "team_id": 12,
    "include_children": True,
}


def cfg():
    return {"configurable": {"caller_identity": CALLER_IDENTITY}}


class _FrozenClock(datetime):
    @classmethod
    def now(cls, tz=None):
        moment = datetime(2026, 12, 16, 7, 30, tzinfo=timezone.utc)
        if tz is None:
            return moment
        return moment.astimezone(tz)


def test_log_constructor_has_no_identity_params():
    from apps.opspilot.metis.llm.tools.log import CONSTRUCTOR_PARAMS

    assert CONSTRUCTOR_PARAMS == []


def test_log_list_groups_maps_to_rpc():
    with patch("apps.opspilot.metis.llm.tools.log.utils.LogOperationAnaRpc") as rpc_cls:
        rpc_cls.return_value.list_log_groups.return_value = {"result": True, "data": [{"id": "default", "name": "默认"}]}
        out = log_list_groups.invoke({}, config=cfg())
    assert out["data"][0]["id"] == "default"
    kwargs = rpc_cls.return_value.list_log_groups.call_args.kwargs
    assert kwargs["user_info"]["team"] == 12


def test_log_search_structured_defaults_time_when_omitted():
    with patch("apps.opspilot.metis.llm.tools.log.utils.LogOperationAnaRpc") as rpc_cls:
        rpc_cls.return_value.search_structured.return_value = {"result": True, "data": []}
        out = log_search_structured.invoke({"keyword": "timeout"}, config=cfg())
    assert out["success"] is True
    query_data = rpc_cls.return_value.search_structured.call_args.kwargs["query_data"]
    assert query_data["keywords"] == ["timeout"]
    assert len(query_data["time_range"]) == 2


def test_log_search_structured_reads_naive_time_in_user_timezone():
    with patch("apps.opspilot.metis.llm.tools.log.utils.LogOperationAnaRpc") as rpc_cls:
        rpc_cls.return_value.search_structured.return_value = {"result": True, "data": []}
        config = cfg()
        config["configurable"]["user_timezone"] = "Asia/Shanghai"
        out = log_search_structured.invoke(
            {"keyword": "日志", "start": "2026-10-21 14:53:09", "end": "2026-10-21 15:03:09"},
            config=config,
        )
    assert out["success"] is True
    query_data = rpc_cls.return_value.search_structured.call_args.kwargs["query_data"]
    assert query_data["time_range"] == ["2026-10-21T06:53:09.000Z", "2026-10-21T07:03:09.000Z"]


def test_log_search_structured_requires_paired_time():
    out = log_search_structured.invoke({"start": "2026-09-11T00:00:00Z"}, config=cfg())
    assert "start and end must be provided together" in out["error"]


def test_log_search_accepts_now_relative_window():
    with patch("apps.opspilot.metis.llm.tools.log.queries.datetime", _FrozenClock), patch(
        "apps.opspilot.metis.llm.tools.log.utils.LogOperationAnaRpc"
    ) as rpc_cls:
        rpc_cls.return_value.search_structured.return_value = {"result": True, "data": []}
        out = log_search_structured.invoke(
            {"keyword": "error", "start": "now-30m", "end": "now", "limit": 100},
            config=cfg(),
        )
    assert out["success"] is True
    query_data = rpc_cls.return_value.search_structured.call_args.kwargs["query_data"]
    assert query_data["time_range"] == ["2026-12-16T07:00:00.000Z", "2026-12-16T07:30:00.000Z"]


def test_omitted_time_keeps_the_window_named_in_the_question():
    config = cfg()
    config["configurable"]["user_message"] = "帮我查一下最近 30 分钟的错误日志，看看主要集中在哪些服务。"
    with patch("apps.opspilot.metis.llm.tools.log.queries.datetime", _FrozenClock), patch(
        "apps.opspilot.metis.llm.tools.log.utils.LogOperationAnaRpc"
    ) as rpc_cls:
        rpc_cls.return_value.search_structured.return_value = {"result": True, "data": []}
        out = log_search_structured.invoke({"keyword": "error", "limit": 100}, config=config)
    assert out["success"] is True
    query_data = rpc_cls.return_value.search_structured.call_args.kwargs["query_data"]
    assert query_data["time_range"] == ["2026-12-16T07:00:00.000Z", "2026-12-16T07:30:00.000Z"]


def test_bad_time_tells_the_caller_not_to_drop_the_range():
    out = log_search_structured.invoke({"start": "yesterday", "end": "now"}, config=cfg())
    assert out["success"] is False
    assert "不要去掉 start 和 end" in out["error"]


def test_full_page_is_not_the_whole_window():
    with patch("apps.opspilot.metis.llm.tools.log.utils.LogOperationAnaRpc") as rpc_cls:
        rpc_cls.return_value.search_structured.return_value = {"result": True, "data": [{"message": "x"}, {"message": "y"}]}
        out = log_search_structured.invoke(
            {"keyword": "error", "start": "2026-12-16T07:00:00Z", "end": "2026-12-16T07:30:00Z", "limit": 2},
            config=cfg(),
        )
    assert out["success"] is True
    assert "不是该时间范围内的全部日志" in out["page_note"]


def test_log_search_status_and_time_do_not_become_keywords():
    config = cfg()
    config["configurable"]["user_timezone"] = "Asia/Shanghai"
    config["configurable"]["user_message"] = "查询最近24小时的日志"
    with patch("apps.opspilot.metis.llm.tools.log.utils.LogOperationAnaRpc") as rpc_cls:
        rpc_cls.return_value.search_structured.return_value = {"result": True, "data": []}
        log_search_structured.invoke(
            {"keyword": "活动", "start": "2026-10-21 14:53:09", "end": "2026-10-21 15:03:09"},
            config=config,
        )
    query_data = rpc_cls.return_value.search_structured.call_args.kwargs["query_data"]
    assert query_data["keywords"] == []
    assert query_data["time_range"] == ["2026-10-21T06:53:09.000Z", "2026-10-21T07:03:09.000Z"]


def test_log_search_structured_maps_to_rpc():
    with patch("apps.opspilot.metis.llm.tools.log.utils.LogOperationAnaRpc") as rpc_cls:
        rpc_cls.return_value.search_structured.return_value = {"result": True, "data": []}
        out = log_search_structured.invoke(
            {"start": "2026-09-11T00:00:00Z", "end": "2026-09-11T01:00:00Z", "keyword": "error"},
            config=cfg(),
        )
    assert out["success"] is True
    query_data = rpc_cls.return_value.search_structured.call_args.kwargs["query_data"]
    assert query_data["keywords"] == ["error"]
    assert query_data["time_range"][0].startswith("2026-09-11")


def test_log_search_raw_reads_naive_time_in_user_timezone():
    with patch("apps.opspilot.metis.llm.tools.log.utils.LogOperationAnaRpc") as rpc_cls:
        rpc_cls.return_value.search_structured.return_value = {"result": True, "data": []}
        config = cfg()
        config["configurable"]["user_timezone"] = "Asia/Shanghai"
        out = log_search_raw.invoke(
            {
                "query": 'host:"web-1"',
                "start": "2026-10-21 14:53:09",
                "end": "2026-10-21 15:03:09",
            },
            config=config,
        )
    assert out["success"] is True
    query_data = rpc_cls.return_value.search_structured.call_args.kwargs["query_data"]
    assert query_data["time_range"] == ["2026-10-21T06:53:09.000Z", "2026-10-21T07:03:09.000Z"]


def test_log_search_raw_requires_query():
    out = log_search_raw.invoke({"query": ""}, config=cfg())
    assert out["error"] == "query is required"


def test_log_search_raw_maps_to_structured_rpc():
    with patch("apps.opspilot.metis.llm.tools.log.utils.LogOperationAnaRpc") as rpc_cls:
        rpc_cls.return_value.search_structured.return_value = {"result": True, "data": []}
        out = log_search_raw.invoke(
            {
                "query": 'host:"web-1"',
                "start": "2026-09-11T00:00:00Z",
                "end": "2026-09-11T01:00:00Z",
                "log_group_ids": ["g1"],
            },
            config=cfg(),
        )
    assert out["success"] is True
    query_data = rpc_cls.return_value.search_structured.call_args.kwargs["query_data"]
    assert query_data["query"] == 'host:"web-1"'
    assert query_data["log_group_ids"] == ["g1"]


def test_log_parameters_say_what_a_word_matches():
    structured = log_search_structured.args_schema.model_json_schema()["properties"]
    raw = log_search_raw.args_schema.model_json_schema()["properties"]
    assert "不会匹配 level" in structured["keyword"]["description"]
    assert "level:ERROR" in raw["query"]["description"]
    assert "now-30m" in structured["start"]["description"]
    assert "只是一页" in raw["limit"]["description"]
    assert "到此停止" not in log_search_structured.description
    assert "到此停止" not in log_search_raw.description


def test_log_tools_require_caller_identity():
    out = log_list_groups.invoke({}, config={"configurable": {}})
    assert "caller_identity" in out["error"]
