from unittest.mock import patch

import pytest
from django.test import override_settings

from apps.opspilot.metis.llm.common.chat_message import AIMessage
from apps.opspilot.metis.llm.middleware.terminal_user_choice import finalize_tool_question
from apps.opspilot.metis.llm.tools.job_mgmt.tools import job_mgmt_run_custom
from apps.opspilot.services.chat_service import _attach_pending_question
from apps.opspilot.utils.pending_question import peek_pending_question
from apps.rpc.job_opspilot import ACTION_SEARCH_TARGETS

OWNER = {"username": "reader", "domain": "example", "team_id": 1, "include_children": False}
TARGET = {"source": "node_mgmt", "id": "default-container", "name": "chronyd", "ip": "192.0.2.13"}
ORIGINAL = "在Linux系统上进行重启chronyd服务并自动查看服务运行状态的运维任务。"


@pytest.fixture(autouse=True)
def local_cache():
    caches = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "interactive-job-target"}}
    # 工具包装器会清理其他测试可能打开的数据库连接。本文件的工具依赖只有缓存和已替换的网关。
    with override_settings(CACHES=caches), patch("apps.opspilot.utils.db_cleanup.close_old_connections"):
        from django.core.cache import cache

        cache.clear()
        yield


@pytest.mark.parametrize("case", ["inventory", "gateway", "id_only", "negated_ip", "explicit_ip", "explicit_name", "explicit_primary_id", "direct"])
def test_only_an_inferred_interactive_host_requires_a_target_choice(case):
    originals = {
        "negated_ip": f"不要在 {TARGET['ip']} 上执行。请在合适的 Linux 节点做只读检查。",
        "explicit_ip": f"在 {TARGET['ip']} 上做只读检查。",
        "explicit_name": f"请在主机{TARGET['name']}上做只读检查。",
        "explicit_primary_id": f"对 ({TARGET['source']}:{TARGET['id']}) 做只读检查。",
    }
    task = originals.get(case, ORIGINAL)
    configurable = {
        "caller_identity": OWNER,
        "skill_session_id": case,
        "user_message": task,
        "user_requests": [task],
        "_opspilot_require_job_target_choice": case != "direct",
        "_job_target_candidates": [TARGET] if case == "inventory" else [],
    }
    config = {"configurable": configurable}
    args = {
        "script_type": "shell",
        "script_content": "command -v componentctl",
        "target_source": TARGET["source"],
        "target_ids": TARGET["id"],
        "prepare_followup": True,
    }
    call = {"id": "draft", "name": job_mgmt_run_custom.name, "args": args, "type": "tool_call"}

    def exact_lookup(action, actor, query):
        assert action == ACTION_SEARCH_TARGETS and actor["team"] == OWNER["team_id"]
        assert query["source"] == TARGET["source"] and query["exact_refs"] == [TARGET["id"]]
        data = {"ids": {TARGET["id"]: TARGET["id"]}}
        if case != "id_only":
            data["targets"] = [{"name": TARGET["name"], "ip": TARGET["ip"]}]
        return {"result": True, "data": data}

    with (
        patch("apps.opspilot.services.job_tool_service._call", side_effect=exact_lookup),
        patch("apps.opspilot.services.job_tool_service._submit_script") as submit,
    ):
        result = job_mgmt_run_custom.invoke(call, config=config)
        if case not in {"inventory", "gateway", "id_only", "negated_ip"}:
            assert result.artifact["job_confirmation"]["target_ids"] == TARGET["id"]
            submit.assert_not_called()
            return

        assert result.artifact["job_target_options"] == ([{**TARGET, "name": "", "ip": ""}] if case == "id_only" else [TARGET])
        assert "job_confirmation" not in result.artifact
        finalize_tool_question(messages=[AIMessage(content="", tool_calls=[call]), result], config=config)
        pending = peek_pending_question(f"skill:{case}")
        option = pending["options"][0]
        if case == "id_only":
            assert option["label"] == f"目标编号 {TARGET['id']}"
            blank = {"extra_config": {"caller_identity": OWNER}}
            _attach_pending_question(blank, {"skill_session_id": case, "user_message": ""})
            assert "pending_question" not in blank["extra_config"]
            assert peek_pending_question(f"skill:{case}")["choice_id"] == pending["choice_id"]
        chat = {"extra_config": {"caller_identity": OWNER}}
        _attach_pending_question(chat, {"skill_session_id": case, "choice_id": pending["choice_id"], "choice_option": option["key"]})
        selected = chat["extra_config"]["pending_question"]["selected_job_target"]
        assert selected["id"] == TARGET["id"] and "job_confirmation" not in pending

        bound = {"configurable": {**configurable, "_selected_job_target": selected}}
        proposed = job_mgmt_run_custom.invoke({**call, "id": "continue"}, config=bound)
        assert proposed.artifact["job_confirmation"]["target_ids"] == TARGET["id"]
        if case == "id_only":
            assert f"已选目标：目标编号 {TARGET['id']}" in proposed.artifact["job_confirmation"]["question"]
        submit.assert_not_called()
