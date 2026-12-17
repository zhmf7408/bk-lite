"""DeepAgent 辅助方法单测。技能对话不再编译这张图。"""

import asyncio
import json
import os
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from apps.opspilot.metis.llm.chain.node import ToolsNodes, _bounded_log_field, _missing_params_log_args

pytestmark = pytest.mark.unit


def _tool(name):
    t = MagicMock()
    t.name = name
    return t


_HITL_ALWAYS_ON = frozenset({"request_user_choice"})


def _assert_visible_tool_steps(actual_calls, expected_steps):
    """规划工具按集合包含关系断言，执行步只允许额外出现 HITL 选择卡。"""
    assert len(actual_calls) == len(expected_steps), (actual_calls, expected_steps)
    for actual, expected in zip(actual_calls, expected_steps):
        actual_set, expected_set = set(actual), set(expected)
        extra = actual_set - expected_set
        assert expected_set <= actual_set, (actual, expected)
        assert extra <= _HITL_ALWAYS_ON, (actual, expected)


def _assert_registered_tool_names(tools, expected_names):
    names = {getattr(tool, "name", "") for tool in tools}
    expected = set(expected_names)
    extra = names - expected
    assert expected <= names, names
    assert extra <= _HITL_ALWAYS_ON, names


def _request(**overrides):
    base = dict(
        system_message_prompt="你是运维助手",
        naive_rag_request=[],
        extra_config={},
        approval_config=None,
        user_id="u1",
        thread_id="thread-ut-1",
    )
    base.update(overrides)
    return SimpleNamespace(**base)


class TestBuildInterruptOn:
    def test_disabled_returns_none(self):
        n = ToolsNodes()
        req = _request(approval_config=SimpleNamespace(enabled=False, tools=[]))
        assert n._build_interrupt_on(req, [_tool("a")]) is None

    def test_no_approval_config_returns_none(self):
        n = ToolsNodes()
        assert n._build_interrupt_on(_request(), [_tool("a")]) is None

    def test_named_tools_only(self):
        n = ToolsNodes()
        req = _request(approval_config=SimpleNamespace(enabled=True, tools=["danger_tool"]))
        result = n._build_interrupt_on(req, [_tool("danger_tool"), _tool("safe_tool")])
        assert result == {"danger_tool": True}

    def test_metadata_approval_required_unions_named_tools(self):
        n = ToolsNodes()
        exec_tool = MagicMock()
        exec_tool.name = "exec_in_pod"
        exec_tool.metadata = {"approval": {"required": True}}
        req = _request(approval_config=SimpleNamespace(enabled=True, tools=["danger_tool"]))
        result = n._build_interrupt_on(req, [_tool("danger_tool"), exec_tool, _tool("safe_tool")])
        assert result == {"danger_tool": True, "exec_in_pod": True}

    def test_metadata_approval_required_ignored_when_approval_disabled(self):
        n = ToolsNodes()
        exec_tool = MagicMock()
        exec_tool.name = "exec_in_pod"
        exec_tool.metadata = {"approval": {"required": True}}
        req = _request(approval_config=SimpleNamespace(enabled=False, tools=[]))
        assert n._build_interrupt_on(req, [exec_tool]) is None

    def test_empty_tools_means_all_business_tools_excluding_builtins(self):
        n = ToolsNodes()
        req = _request(approval_config=SimpleNamespace(enabled=True, tools=[]))
        tools = [_tool("shell"), _tool("read_file"), _tool("write_todos"), _tool("k8s")]
        result = n._build_interrupt_on(req, tools)
        # deepagents 内置工具（read_file/write_todos）被排除
        assert result == {"shell": True, "k8s": True}


class TestCollectTools:
    def test_unattended_does_not_expose_choice_tool(self):
        n = ToolsNodes()
        n.all_tools = [_tool("monitor_list_objects")]
        with patch.object(ToolsNodes, "_build_knowledge_retrieve_tool", return_value=None):
            tools = n._collect_deepagent_tools(_request(extra_config={"unattended": True}))
        assert [tool.name for tool in tools] == ["monitor_list_objects"]

    def test_unattended_k8s_report_uses_default_without_question(self):
        node = ToolsNodes()
        node._enable_config_analysis_report = lambda: True
        node._enable_repair_diff_report = lambda: True
        node._emit_k8s_repair_report = AsyncMock()
        config = {"configurable": {"graph_request": _request(extra_config={"unattended": True})}}
        with (
            patch(
                "apps.opspilot.metis.llm.chain.node.find_pending_k8s_analysis_choice",
                return_value={
                    "_deployments_full": [{"name": "api"}],
                    "problematic": 1,
                },
            ),
            patch("apps.opspilot.metis.llm.chain.node.finalize_user_choice") as choice,
        ):
            assert asyncio.run(node._run_pending_k8s_repair_workflow([], config)) is True
        assert node._emit_k8s_repair_report.await_args.args[1] == "all"
        choice.assert_not_called()

    def test_uses_all_tools_and_appends_kb_tool(self):
        n = ToolsNodes()
        n.all_tools = [_tool("shell"), _tool("k8s")]
        kb = _tool("knowledge_retrieve")
        with patch.object(ToolsNodes, "_build_knowledge_retrieve_tool", return_value=kb):
            tools = n._collect_deepagent_tools(_request())
        names = [t.name for t in tools]
        assert names[:3] == ["shell", "k8s", "knowledge_retrieve"]
        assert "request_user_choice" in names

    def test_no_kb_tool_when_none(self):
        n = ToolsNodes()
        n.all_tools = [_tool("shell")]
        with patch.object(ToolsNodes, "_build_knowledge_retrieve_tool", return_value=None):
            tools = n._collect_deepagent_tools(_request())
        names = [t.name for t in tools]
        assert names[0] == "shell"
        assert "request_user_choice" in names

    def test_empty_catalog_does_not_inject_choice_tool(self):
        n = ToolsNodes()
        n.all_tools = []
        with patch.object(ToolsNodes, "_build_knowledge_retrieve_tool", return_value=None):
            tools = n._collect_deepagent_tools(_request())
        assert tools == []
        assert ToolsNodes._should_use_lightweight_direct_reply(tools, []) is True

    def test_choice_tool_is_always_visible_for_planned_steps(self):
        n = ToolsNodes()
        n.all_tools = [_tool("monitor_list_object_instances")]
        with patch.object(ToolsNodes, "_build_knowledge_retrieve_tool", return_value=None):
            tools = n._collect_deepagent_tools(_request())
        always_visible, _hidden = n._build_planned_execution_tool_visibility(
            skill_sources=[],
            skills_only_plan=False,
            registered_tools=tools,
        )
        assert "request_user_choice" in always_visible


class TestSkillBackendSources:
    def test_no_packages_returns_none_empty(self):
        n = ToolsNodes()
        with patch.object(ToolsNodes, "_resolve_skill_packages", return_value=[]):
            backend, sources, sandbox_dir = n._build_skill_backend_and_sources(_request())
        assert backend is None and sources == [] and sandbox_dir is None

    def test_materializes_packages_into_local_workspace(self):
        from apps.opspilot.services.python_sandbox.skill_backend import LocalSkillBackend

        node = ToolsNodes()
        packages = [{"name": "k8s-triage"}, {"name": "log-analysis"}]
        sandbox = MagicMock(workspace="/tmp/opspilot-test")
        with (
            patch("deepagents.backends.LocalShellBackend") as host_backend,
            patch("apps.opspilot.services.python_sandbox.provisioning.materialize_local_skill") as materialize,
        ):
            backend, sources, directory = node._build_skill_backend_and_sources(_request(), packages=packages, sandbox=sandbox)
        assert isinstance(backend, LocalSkillBackend)
        assert backend.sandbox is sandbox
        assert sources == ["/skills/"] and directory is None
        assert materialize.call_count == 2
        host_backend.assert_not_called()
        sandbox.execute_command.assert_not_called()

    def test_skill_deps_install_in_workspace_only_once_per_package(self):
        from deepagents.backends.protocol import ExecuteResponse

        from apps.opspilot.services.python_sandbox.skill_backend import LocalSkillBackend

        sandbox = MagicMock(workspace="/tmp/opspilot-test")
        sandbox.execute_command.side_effect = lambda *args, **kwargs: ExecuteResponse(output="ok", exit_code=0)
        backend = LocalSkillBackend(sandbox)
        backend.set_packages([{"name": "demo", "required_python_packages": ["pandas"]}])
        backend.execute("python /skills/demo/script.py")
        backend.execute("python /skills/demo/script.py")
        commands = [call.args[0] for call in sandbox.execute_command.call_args_list]
        assert len([command for command in commands if "pip install" in command]) == 1
        assert "npm install" in commands[0]
        assert "pandas" in commands[0]

    def test_ppt_master_execute_does_not_pip_install(self):
        from deepagents.backends.protocol import ExecuteResponse

        from apps.opspilot.services.python_sandbox.skill_backend import LocalSkillBackend

        sandbox = MagicMock(workspace="/tmp/opspilot-test")
        sandbox.execute_command.side_effect = lambda *args, **kwargs: ExecuteResponse(output="ok", exit_code=0)
        backend = LocalSkillBackend(sandbox)
        backend.set_packages(
            [
                {
                    "package_id": "ppt-master",
                    "name": "ppt-master",
                    "required_python_packages": ["PyMuPDF", "edge-tts"],
                }
            ]
        )
        result = backend.execute("python /skills/ppt-master/scripts/svg_to_pptx.py projects/a")
        commands = [call.args[0] for call in sandbox.execute_command.call_args_list]
        assert result.exit_code == 0
        assert not any("pip install" in command or "npm install" in command for command in commands)
        assert any("svg_to_pptx.py" in command for command in commands)

    def test_materialize_failure_is_explicit_without_host_fallback(self):
        node = ToolsNodes()
        error = RuntimeError("boom")
        with (
            patch("deepagents.backends.LocalShellBackend") as host_backend,
            patch("apps.opspilot.services.python_sandbox.provisioning.materialize_local_skill", side_effect=error),
        ):
            with pytest.raises(RuntimeError) as caught:
                node._build_skill_backend_and_sources(_request(), packages=[{"name": "a"}], sandbox=MagicMock())
        assert caught.value is error
        host_backend.assert_not_called()

    def test_sandbox_env_excludes_host_secrets(self):
        n = ToolsNodes()
        os.environ["DB_PASSWORD"] = "should-not-leak"
        try:
            env = n._sandbox_env("/tmp/run-xyz")
        finally:
            os.environ.pop("DB_PASSWORD", None)
        assert "DB_PASSWORD" not in env
        allowed = {"PATH", "LANG", "LC_ALL", "TMPDIR", "HOME", "KUBECONFIG", "PYTHONIOENCODING", "PYTHONUTF8"}
        allowed.update(n._WINDOWS_SOCKET_ENV_KEYS)
        assert set(env).issubset(allowed)
        assert env["TMPDIR"] == "/tmp/run-xyz"
        if os.name == "nt":
            assert env.get("SystemRoot")
            assert "SYSTEMROOT" not in env
            assert env.get("TEMP") == "/tmp/run-xyz"
            assert env.get("TMP") == "/tmp/run-xyz"
            path_entries = env["PATH"].split(os.pathsep)
            assert any(p.lower().endswith("\\system32") or p.lower().endswith("/system32") for p in path_entries)

    def test_sandbox_env_can_create_socket(self):
        """精简沙箱 env 必须能初始化套接字。Windows 缺 SystemRoot 会 WinError 10106。"""
        n = ToolsNodes()
        env = n._sandbox_env(os.path.abspath("/tmp/run-socket"))
        completed = subprocess.run(
            [sys.executable, "-c", "import socket; socket.socket().close()"],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert completed.returncode == 0, completed.stderr

    def test_cleanup_sandbox_removes_dir(self):
        import tempfile

        n = ToolsNodes()
        d = tempfile.mkdtemp(prefix="run-")
        assert os.path.isdir(d)
        n._cleanup_sandbox(d)
        assert not os.path.exists(d)
        n._cleanup_sandbox(None)  # None 安全

    def test_sandbox_prefers_runtime_python_when_parent_path_only_has_system_python(self):
        n = ToolsNodes()

        with patch.dict(os.environ, {"PATH": os.pathsep.join(["/usr/bin", "/bin"])}):
            env = n._sandbox_env("/tmp/run-python-path")

        path_entries = env["PATH"].split(os.pathsep)
        assert path_entries[0] == os.path.dirname(sys.executable)
        python_cmd = "python" if os.name == "nt" else "python3"
        completed = subprocess.run(
            [python_cmd, "-c", "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert completed.stdout.strip() == f"{sys.version_info.major}.{sys.version_info.minor}"


def test_should_use_lightweight_direct_reply():
    from apps.opspilot.metis.llm.chain.node import ToolsNodes
    from apps.opspilot.metis.llm.tools.resident_builtins import forced_resident_steps

    assert ToolsNodes._should_use_lightweight_direct_reply([], []) is True
    assert ToolsNodes._should_use_lightweight_direct_reply([], None) is True
    assert ToolsNodes._should_use_lightweight_direct_reply([_tool("request_user_choice")], []) is True
    assert ToolsNodes._should_use_lightweight_direct_reply([_tool("shell")], []) is False
    assert ToolsNodes._should_use_lightweight_direct_reply([_tool("shell"), _tool("request_user_choice")], []) is False
    assert ToolsNodes._should_use_lightweight_direct_reply([], ["/skills/"]) is False
    assert bool(forced_resident_steps("生成一个excel文件", {"generate_attachment_file"})) is True
    assert bool(forced_resident_steps("你好", {"generate_attachment_file"})) is False
    assert ToolsNodes._should_use_lightweight_direct_reply([_tool("generate_attachment_file")], []) is True
    assert ToolsNodes._should_use_lightweight_direct_reply([_tool("get_current_time")], []) is True


def test_should_use_lightweight_after_empty_plan():
    from apps.opspilot.metis.llm.agent.tool_execution_planner import ToolExecutionPlan, ToolExecutionStep
    from apps.opspilot.metis.llm.chain.node import ToolsNodes

    assert ToolsNodes._should_use_lightweight_after_empty_plan(ToolExecutionPlan(goal="hi", steps=[])) is True
    assert (
        ToolsNodes._should_use_lightweight_after_empty_plan(
            ToolExecutionPlan(goal="use skill", steps=[ToolExecutionStep(objective="读技能", tools=["__use_skills__"])])
        )
        is False
    )


def test_build_lightweight_system_prompt_is_short():
    from apps.opspilot.metis.llm.chain.node import ToolsNodes

    prompt = ToolsNodes._build_lightweight_system_prompt("你是运维助手")
    assert "你是运维助手" in prompt
    assert "直接用中文简洁回答用户" not in prompt
    english = ToolsNodes._build_lightweight_system_prompt("Reply in English")
    assert "Reply in English" in english
    assert "直接用中文简洁回答用户" not in english
    assert "DeepAgent" not in prompt
    assert "write_todos" not in prompt
    assert "read_file" not in prompt
    assert len(prompt) < 500
    with_skills = ToolsNodes._build_lightweight_system_prompt("你是运维助手", skills_available=True)
    assert "不需要调用工具或读取技能文件" in with_skills
    assert "当前没有可用工具与技能" not in with_skills


def test_planned_step_already_answered_detects_markdown_table():
    from apps.opspilot.metis.llm.common.chat_message import AIMessage, ToolMessage

    table = "已成功查询\n\n| 序号 | sAMAccountName |\n| --- | --- |\n| 1 | Administrator |"
    assert ToolsNodes._planned_step_already_answered([AIMessage(content=table)]) is True
    assert ToolsNodes._planned_step_already_answered([AIMessage(content="执行结果 1")]) is False
    assert ToolsNodes._planned_step_already_answered([ToolMessage(content=table, tool_call_id="t1")]) is False
    evidence = "日志获取完成。\n\n**关键证据确认：**\n- MLflow 返回 RESOURCE_DOES_NOT_EXIST。\n" "证据链已闭环，确认为模型依赖缺失导致的启动失败。"
    assert ToolsNodes._planned_step_already_answered([AIMessage(content=evidence)]) is False
    dump = (
        "## 事件描述\nPod 重启。\n\n## 涉及对象清单\n| Pod | Status | Reason | Restart Count |\n"
        "| --- | --- | --- | --- |\n| a | Running | OOMKilled | 5 |\n\n## 链路分析\n步骤 1：OOM。\n\n## 调查结论\n堆内存不足。"
    )
    assert ToolsNodes._looks_like_step_investigation_dump(dump) is True
    assert ToolsNodes._planned_step_already_answered([AIMessage(content=dump)]) is False
    partial = (
        "## 事件概述\n探针失败。\n\n## 异常对象清单\n| 对象 | 状态/现象 | 重启次数 | 关键事件 | 是否已定位 |\n"
        "| --- | --- | --- | --- | --- |\n| pod/a | Ready=false | 1 | connection refused | 是 |\n\n## 根因分析\n模型缺失。"
    )
    assert ToolsNodes._looks_like_complete_rca_report(partial) is False
    assert ToolsNodes._planned_step_already_answered([AIMessage(content=partial)]) is False
    untitled = (
        "## 事件概述\n探针失败。\n\n## 异常对象清单\n| 对象 | 状态/现象 | 重启次数 | 关键事件 | 是否已定位 |\n"
        "| --- | --- | --- | --- | --- |\n| pod/a | Ready=false | 1 | connection refused | 是 |\n\n"
        "## 根因分析\n模型缺失。\n\n## 修复建议\n核对模型 URI。\n\n## 待确认项\n无。"
    )
    assert ToolsNodes._looks_like_complete_rca_report(untitled) is False
    assert ToolsNodes._planned_step_already_answered([AIMessage(content=untitled)]) is False
    report = (
        "# RCA 报告\n\n## 事件概述\n探针失败。\n\n## 异常对象清单\n| 对象 | 状态/现象 | 重启次数 | 关键事件 | 是否已定位 |\n"
        "| --- | --- | --- | --- | --- |\n| pod/a | Ready=false | 1 | connection refused | 是 |\n\n"
        "## 根因分析\n模型缺失。\n\n## 修复建议\n核对模型 URI。\n\n## 待确认项\n无。"
    )
    assert ToolsNodes._looks_like_complete_rca_report(report) is True
    assert ToolsNodes._looks_like_evidence_note(report) is False
    assert ToolsNodes._planned_step_already_answered([AIMessage(content=report)]) is True
    restart = (
        "## 时间基准\n现在 2026-09-04。\n\n## 对象与结论\nCrashLoop 仍在发生。\n\n"
        "## 证据\nlast_state exit=1；previous_tail 含 bind() failed。\n\n"
        "## 原因\nNginx 无法绑定 80 端口，置信度高。\n\n## 建议与待确认\n检查 hostPort/权限。"
    )
    assert ToolsNodes._looks_like_complete_restart_reason_report(restart) is True
    assert ToolsNodes._looks_like_complete_rca_report(restart) is False
    assert ToolsNodes._planned_step_already_answered([AIMessage(content=restart)]) is True


def test_should_skip_planned_summary_for_multi_step_table():
    from apps.opspilot.metis.llm.common.chat_message import AIMessage

    table = "| Pod | 重启次数 |\n| --- | --- |\n| a | 1 |"
    later = "以上名单累计重启均发生在 24 小时前，今天 0 次。"
    messages = [AIMessage(content=table), AIMessage(content=later)]
    assert ToolsNodes._planned_output_has_markdown_table(messages) is True
    assert ToolsNodes._should_skip_planned_summary(messages, completed_step_count=3) is True
    stubs = [AIMessage(content="执行结果 1"), AIMessage(content="执行结果 2")]
    assert ToolsNodes._should_skip_planned_summary(stubs, completed_step_count=2) is False
    prose = [AIMessage(content="已拿到事件时间，今天没有新的重启。")]
    assert ToolsNodes._should_skip_planned_summary(prose, completed_step_count=2) is False
    assert ToolsNodes._should_skip_planned_summary(prose, completed_step_count=1) is True
    evidence = [AIMessage(content=("日志获取完成。\n\n**关键证据确认：**\n" "- 应用启动失败，端口 3000 未监听。\n" "证据链已闭环，确认为模型依赖缺失导致的启动失败。"))]
    assert ToolsNodes._should_skip_planned_summary(evidence, completed_step_count=1) is False
    assert ToolsNodes._should_skip_planned_summary(evidence, completed_step_count=3) is False
    dump = [AIMessage(content=("## 事件描述\nPod 重启。\n\n## 涉及对象清单\n| Pod | Reason |\n| --- | --- |\n" "| a | OOMKilled |\n\n## 调查结论\n堆内存不足。"))]
    assert ToolsNodes._should_skip_planned_summary(dump, completed_step_count=1) is False
    assert ToolsNodes._should_skip_planned_summary(dump, completed_step_count=3) is False
    restart = [AIMessage(content=("## 时间基准\n现在 2026-09-04。\n\n## 对象与结论\nCrashLoop。\n\n" "## 证据\nprevious_tail bind failed。\n\n## 原因\n端口占用。"))]
    assert ToolsNodes._should_skip_planned_summary(restart, completed_step_count=1) is True
    assert ToolsNodes._should_skip_planned_summary(restart, completed_step_count=2) is True
    rca_prompt_mode = "alert_rca"
    assert ToolsNodes._should_skip_planned_summary(prose, completed_step_count=1, report_mode=rca_prompt_mode) is False
    assert ToolsNodes._should_skip_planned_summary(dump, completed_step_count=1, report_mode=rca_prompt_mode) is False
    complete_rca = [
        AIMessage(
            content=(
                "# RCA 报告\n\n## 事件概述\n对象不可见。\n\n## 异常对象清单\n| 对象 | 状态/现象 | 重启次数 | 关键事件 | 是否已定位 |\n"
                "| --- | --- | --- | --- | --- |\n| pod/a | 当前集群无匹配 | 未知 | lookup_exhausted | 否 |\n\n"
                "## 根因分析\n无法定位 namespace。\n\n## 修复建议\n核对集群。\n\n## 待确认项\n对象是否已删除。"
            )
        )
    ]
    assert ToolsNodes._should_skip_planned_summary(complete_rca, completed_step_count=1, report_mode=rca_prompt_mode) is True
    assert ToolsNodes._should_skip_planned_summary(prose, completed_step_count=1, require_formatted_report=True) is False


def test_should_not_skip_planned_summary_for_transitional_last_step():
    """最后一步写成「接下来将…」过渡句时，即使前面有表也不跳过总结轮。"""
    from apps.opspilot.metis.llm.common.chat_message import AIMessage

    transitional = "工单 ALERT-2023-0824-001：nginx 返回 403。\n\n" "| 工单 | 现象 |\n| --- | --- |\n| ALERT-001 | 403 |\n\n" "已获取该工单中的集群信息。接下来将进行排查这些业务组件告警详情。"
    assert ToolsNodes._looks_like_transitional_step_answer(transitional) is True
    assert ToolsNodes._planned_step_already_answered([AIMessage(content=transitional)]) is False
    assert ToolsNodes._should_skip_planned_summary([AIMessage(content=transitional)], completed_step_count=4) is False

    earlier_table = "| Pod | 状态 |\n| --- | --- |\n| nginx | Ready |"
    later_transition = "已拿到节点列表。接下来我们将验证这些业务组件的告警详情。"
    messages = [AIMessage(content=earlier_table), AIMessage(content=later_transition)]
    assert ToolsNodes._planned_output_has_markdown_table(messages) is True
    assert ToolsNodes._looks_like_transitional_step_answer(later_transition) is True
    assert ToolsNodes._should_skip_planned_summary(messages, completed_step_count=4) is False

    finished = "根因是上游 upstream 超时导致 502，建议扩容并检查健康检查配置。"
    assert ToolsNodes._looks_like_transitional_step_answer(finished) is False
    assert ToolsNodes._should_skip_planned_summary([AIMessage(content=finished)], completed_step_count=1) is True


def test_unapplied_dashboard_reply_replaces_a_false_success():
    from apps.opspilot.metis.llm.chain.node import ToolsNodes
    from apps.opspilot.metis.llm.common.chat_message import AIMessage, ToolMessage

    rejected = json.dumps(
        {"success": False, "error": "方案未写入画布。编号对不上。", "data": {"ok": False, "reason": "canvas_target"}},
        ensure_ascii=False,
    )
    applied = json.dumps(
        {"success": True, "data": {"ok": True, "pageAction": {"name": "dashboard_config_apply", "value": {}}}},
        ensure_ascii=False,
    )
    claim = "分组方案已提交到画布，仅新增了两个分组归属。"
    missed = [
        ToolMessage(content=rejected, tool_call_id="1", name="prepare_dashboard_proposal"),
        AIMessage(content=claim),
    ]
    visible = ToolsNodes._select_visible_planned_messages(missed, summary_ran=False)
    answer = [item for item in visible if getattr(item, "type", "") == "ai"][-1]
    assert "没有写入画布" in str(answer.content)
    assert "已提交" not in str(answer.content)
    summary = ToolsNodes._summarize_planned_step_messages(missed)
    assert "没有写入画布" in summary
    assert "已提交" not in summary

    honest = [
        ToolMessage(content=rejected, tool_call_id="1", name="prepare_dashboard_proposal"),
        AIMessage(content="方案没有写入画布，分组字段不完整。"),
    ]
    kept = ToolsNodes._select_visible_planned_messages(honest, summary_ran=False)
    assert "分组字段不完整" in str([item for item in kept if getattr(item, "type", "") == "ai"][-1].content)

    later = [
        ToolMessage(content=rejected, tool_call_id="1", name="prepare_dashboard_proposal"),
        ToolMessage(content=applied, tool_call_id="2", name="prepare_dashboard_proposal"),
        AIMessage(content=claim),
    ]
    kept_claim = ToolsNodes._select_visible_planned_messages(later, summary_ran=False)
    assert "已提交" in str([item for item in kept_claim if getattr(item, "type", "") == "ai"][-1].content)


def test_select_visible_planned_messages_keeps_last_table_not_cumulative():
    from apps.opspilot.metis.llm.common.chat_message import AIMessage, ToolMessage

    cumulative = "| Pod | 累计重启 |\n| --- | --- |\n| calico | 9 |"
    today = "| Pod | 今天重启 |\n| --- | --- |\n| calico | 0 |"
    messages = [
        AIMessage(content="", tool_calls=[{"id": "1", "name": "get_high_restart_kubernetes_pods", "args": {}}]),
        ToolMessage(content="[{}]", tool_call_id="1"),
        AIMessage(content=cumulative),
        AIMessage(content="", tool_calls=[{"id": "2", "name": "get_resource_events_timeline", "args": {}}]),
        ToolMessage(content="[]", tool_call_id="2"),
        AIMessage(content=today),
    ]
    visible = ToolsNodes._select_visible_planned_messages(messages, summary_ran=False)
    ai = [item for item in visible if getattr(item, "type", "") == "ai" and not getattr(item, "tool_calls", None)]
    assert len(ai) == 1
    assert "今天重启" in str(ai[0].content)
    assert "累计重启" not in str(ai[0].content)
    assert sum(1 for item in visible if getattr(item, "type", "") == "tool") == 2


def test_select_visible_planned_messages_keeps_last_prose_over_earlier_table():
    from apps.opspilot.metis.llm.common.chat_message import AIMessage, ToolMessage

    cumulative = "| Pod | 累计重启 |\n| --- | --- |\n| calico | 9 |"
    later = "以上名单累计重启均发生在 24 小时前，今天 0 次。"
    messages = [
        AIMessage(content="", tool_calls=[{"id": "1", "name": "get_high_restart_kubernetes_pods", "args": {}}]),
        ToolMessage(content="[{}]", tool_call_id="1"),
        AIMessage(content=cumulative),
        AIMessage(content="", tool_calls=[{"id": "2", "name": "get_resource_events_timeline", "args": {}}]),
        ToolMessage(content="[]", tool_call_id="2"),
        AIMessage(content=later),
    ]
    visible = ToolsNodes._select_visible_planned_messages(messages, summary_ran=False)
    ai = [item for item in visible if getattr(item, "type", "") == "ai" and not getattr(item, "tool_calls", None)]
    assert len(ai) == 1
    assert str(ai[0].content) == later
    assert "| Pod |" not in str(ai[0].content)
    assert sum(1 for item in visible if getattr(item, "type", "") == "tool") == 2


def test_select_visible_planned_messages_prefers_complete_rca():
    from apps.opspilot.metis.llm.common.chat_message import AIMessage, ToolMessage

    dump = "## 事件描述\nPod 重启。\n\n| Pod | Reason |\n| --- | --- |\n| a | OOMKilled |\n\n## 调查结论\nOOM。"
    rca = (
        "# RCA 报告\n\n## 事件概述\nOOM 导致重启。\n\n## 异常对象清单\n| 对象 | 状态/现象 | 重启次数 | 关键事件 | 是否已定位 |\n"
        "| --- | --- | --- | --- | --- |\n| pod/a | OOMKilled | 5 | Java heap space | 是 |\n\n"
        "## 根因分析\nJVM 堆不足。\n\n## 修复建议\n提高堆上限。\n\n## 待确认项\n无。"
    )
    messages = [
        ToolMessage(content="{}", tool_call_id="1"),
        AIMessage(content=dump),
        AIMessage(content=rca),
    ]
    visible = ToolsNodes._select_visible_planned_messages(messages, summary_ran=False)
    ai = [item for item in visible if getattr(item, "type", "") == "ai" and not getattr(item, "tool_calls", None)]
    assert len(ai) == 1
    assert "事件概述" in str(ai[0].content)
    assert "# RCA 报告" in str(ai[0].content)
    assert "调查结论" not in str(ai[0].content)


def test_summarize_planned_step_keeps_tool_result_not_investigation_dump():
    from apps.opspilot.metis.llm.common.chat_message import AIMessage, ToolMessage

    dump = "## 事件描述\n重启。\n\n## 调查结论\nOOM。"
    messages = [
        AIMessage(content="", tool_calls=[{"id": "1", "name": "diagnose_kubernetes_pod", "args": {}}]),
        ToolMessage(content='{"last_state":"OOMKilled","exit_code":137}', tool_call_id="1", name="diagnose_kubernetes_pod"),
        AIMessage(content=dump),
    ]
    summary = ToolsNodes._summarize_planned_step_messages(messages)
    assert "OOMKilled" in summary
    assert "事件描述" not in summary
    assert "调查结论" not in summary


def test_summarize_planned_step_for_limit_continue_keeps_carry_over():
    from apps.opspilot.metis.llm.common.chat_message import AIMessage, ToolMessage
    from apps.opspilot.metis.llm.middleware.planned_execution_limits import build_limit_exceeded_message

    instances = json.dumps(
        {
            "success": True,
            "data": [
                {
                    "instance_id": "3f0e6d2a-1c2b-4a5d-9e8f-7a6b5c4d3e2f",
                    "name": "bj-web-server-01",
                }
            ],
        },
        ensure_ascii=False,
    )
    messages = [
        AIMessage(content="", tool_calls=[{"id": "1", "name": "monitor_list_object_instances", "args": {}}]),
        ToolMessage(content=instances, tool_call_id="1", name="monitor_list_object_instances"),
        AIMessage(content="已获取 1 个主机实例。"),
        AIMessage(content=build_limit_exceeded_message("model_calls", used=10, limit=10)),
    ]
    summary = ToolsNodes._summarize_planned_step_for_limit_continue(messages)
    assert "3f0e6d2a-1c2b-4a5d-9e8f-7a6b5c4d3e2f" in summary
    assert "[OPSPILOT_LIMIT:" not in summary
    assert "暂时停止" not in summary


def test_summarize_planned_step_for_limit_continue_stitches_carry_over_on_tool_bits_path():
    """无结论文案且工具原文超过 400 字时，tool_bits 路径也必须带上结构化 carry-over。"""
    from apps.opspilot.metis.llm.chain.deepagent_assembly import _CARRY_OVER_MARKER
    from apps.opspilot.metis.llm.common.chat_message import AIMessage, ToolMessage
    from apps.opspilot.metis.llm.middleware.planned_execution_limits import build_limit_exceeded_message

    instance_id = "9a8b7c6d-5e4f-3a2b-1c0d-ef9876543210"
    padding = "x" * 500
    instances = json.dumps(
        {
            "success": True,
            "padding": padding,
            "data": [{"instance_id": instance_id, "name": "host-far"}],
        },
        ensure_ascii=False,
    )
    assert instance_id not in instances[:400]
    messages = [
        AIMessage(content="", tool_calls=[{"id": "1", "name": "monitor_list_object_instances", "args": {}}]),
        ToolMessage(content=instances, tool_call_id="1", name="monitor_list_object_instances"),
        AIMessage(content=build_limit_exceeded_message("model_calls", used=10, limit=10)),
    ]
    summary = ToolsNodes._summarize_planned_step_for_limit_continue(messages)
    assert _CARRY_OVER_MARKER in summary
    assert f"instance_id={instance_id}" in summary
    assert "[OPSPILOT_LIMIT:" not in summary


def test_summarize_planned_step_carries_row_fields_not_only_counts():
    """写文件的下一步只有摘要。列表结果按原字段留下短标量，长正文不进摘要。"""
    from apps.opspilot.metis.llm.common.chat_message import AIMessage, ToolMessage

    def summary_for(tool_name, payload, prose):
        messages = [
            AIMessage(content="", tool_calls=[{"id": "1", "name": tool_name, "args": {}}]),
            ToolMessage(content=json.dumps(payload, ensure_ascii=False), tool_call_id="1", name=tool_name),
            AIMessage(content=prose),
        ]
        return ToolsNodes._summarize_planned_step_messages(messages)

    logs = summary_for(
        "logs_search",
        {"success": True, "data": {"items": [{"message": "连接超时", "host": "web-01", "level": "error", "body": "正文" * 800}]}},
        "日志共 5 条。",
    )
    assert "message=连接超时" in logs
    assert "host=web-01" in logs
    assert "level=error" in logs
    assert "正文" * 100 not in logs

    alerts = summary_for(
        "alerts_list_alerts",
        {
            "success": True,
            "data": {
                "count": 5,
                "items": [
                    {
                        "alert_id": "SEED-AC-01",
                        "title": "CPU过高",
                        "content": "正文" * 800,
                        "resource_name": "web-01",
                        "created_at": "2026-11-18 10:00:00",
                        "owners": ["张三"],
                    }
                ],
            },
        },
        "活动告警共 5 条。",
    )
    assert "alert_id=SEED-AC-01" in alerts
    assert "resource_name=web-01" in alerts
    assert "created_at=2026-11-18 10:00:00" in alerts
    assert "owners=张三" in alerts
    assert "正文" * 100 not in alerts
    assert "rows_truncated=true" in alerts
    assert "shown=1" in alerts
    assert "total=5" in alerts

    long_title = "标" * 80 + "尾"
    titled = summary_for(
        "alerts_list_alerts",
        {
            "success": True,
            "data": {
                "count": 1,
                "items": [{"title": long_title, "owners": [{"name": "张三"}]}],
            },
        },
        "活动告警共 1 条。",
    )
    assert "title=" + ("标" * 80) in titled
    assert "title=" + long_title not in titled
    assert "owners=张三" in titled
    assert "rows_truncated" not in titled

    page = [{"alert_id": f"A-{index}", "title": "cpu"} for index in range(20)]
    truncated = summary_for(
        "alerts_list_alerts",
        {"success": True, "data": {"count": 100, "items": page}},
        "活动告警共 100 条。",
    )
    assert "rows_truncated=true" in truncated
    assert "shown=20" in truncated
    assert "total=100" in truncated
    assert "total=20" not in truncated


def test_summarize_planned_step_carries_instance_id_into_next_step():
    """查全部主机时第 3 步要用第 2 步查到的 instance_id，摘要只留正文会把它丢掉。"""
    from apps.opspilot.metis.llm.common.chat_message import AIMessage, ToolMessage

    instances = json.dumps(
        {
            "success": True,
            "data": [
                {
                    "id": "3f0e6d2a-1c2b-4a5d-9e8f-7a6b5c4d3e2f",
                    "name": "bj-web-server-01",
                    "ip": "172.16.196.222",
                    "instance_id": "3f0e6d2a-1c2b-4a5d-9e8f-7a6b5c4d3e2f",
                }
            ],
        },
        ensure_ascii=False,
    )
    messages = [
        AIMessage(content="", tool_calls=[{"id": "1", "name": "monitor_list_object_instances", "args": {}}]),
        ToolMessage(content=instances, tool_call_id="1", name="monitor_list_object_instances"),
        AIMessage(content="已获取 1 个主机实例。"),
    ]

    summary = ToolsNodes._summarize_planned_step_messages(messages)

    assert "已获取 1 个主机实例。" in summary
    assert "3f0e6d2a-1c2b-4a5d-9e8f-7a6b5c4d3e2f" in summary
    assert "instance_id=" in summary


def test_published_step_result_keeps_instance_ids_beyond_prose_cap():
    """下一步不能只看前 400 字，否则全部实例会被裁成几条。"""
    from apps.opspilot.metis.llm.chain.deepagent_assembly import compact_completed_step_line
    from apps.opspilot.metis.llm.common.chat_message import AIMessage, ToolMessage

    rows = [{"id": f"1_10.10.60.{index}", "name": f"host-{index}", "instance_id": f"1_10.10.60.{index}"} for index in range(11, 41)]
    messages = [
        AIMessage(content="", tool_calls=[{"id": "1", "name": "monitor_list_object_instances", "args": {}}]),
        ToolMessage(content=json.dumps({"success": True, "data": rows}, ensure_ascii=False), tool_call_id="1", name="monitor_list_object_instances"),
        AIMessage(content="已获取全部主机。" + ("过程说明。" * 80)),
    ]
    published = compact_completed_step_line("列出实例", ToolsNodes._summarize_planned_step_messages(messages))
    assert "1_10.10.60.11" in published
    assert "1_10.10.60.40" in published
    assert published.find("1_10.10.60.40") > 400


def test_summarize_planned_step_carries_monitor_metric_name():
    from apps.opspilot.metis.llm.common.chat_message import AIMessage, ToolMessage

    metrics = json.dumps(
        {"success": True, "data": [{"name": "disk.used_percent", "display_name": "磁盘使用率", "unit": "%"}]},
        ensure_ascii=False,
    )
    messages = [
        AIMessage(content="", tool_calls=[{"id": "1", "name": "monitor_list_object_metrics", "args": {}}]),
        ToolMessage(content=metrics, tool_call_id="1", name="monitor_list_object_metrics"),
        AIMessage(content="已列出指标。"),
    ]

    summary = ToolsNodes._summarize_planned_step_messages(messages)

    assert "metric=disk.used_percent" in summary


def test_summarize_planned_step_does_not_treat_instance_name_as_metric():
    """列实例结果里的 name 是主机名，不能被当成指标名带进下一步。"""
    from apps.opspilot.metis.llm.common.chat_message import AIMessage, ToolMessage

    instances = json.dumps(
        {"success": True, "data": [{"id": "abc-123", "name": "bj-web-server-01", "ip": "172.16.196.222"}]},
        ensure_ascii=False,
    )
    messages = [
        AIMessage(content="", tool_calls=[{"id": "1", "name": "monitor_list_object_instances", "args": {}}]),
        ToolMessage(content=instances, tool_call_id="1", name="monitor_list_object_instances"),
        AIMessage(content="已获取 1 个主机实例。"),
    ]

    summary = ToolsNodes._summarize_planned_step_messages(messages)

    assert "instance_id=abc-123" in summary
    assert "metric=" not in summary


def test_summarize_planned_step_skips_failed_tool_result_facts():
    """失败结果里的 id 不能作为已取得的证据传给后续步骤。"""
    from apps.opspilot.metis.llm.common.chat_message import AIMessage, ToolMessage

    failed = json.dumps({"success": False, "error": "instance_ids 不能为空"}, ensure_ascii=False)
    messages = [
        AIMessage(content="", tool_calls=[{"id": "1", "name": "monitor_list_object_instances", "args": {}}]),
        ToolMessage(content=failed, tool_call_id="1", name="monitor_list_object_instances", status="error"),
        AIMessage(content="查询失败。"),
    ]

    summary = ToolsNodes._summarize_planned_step_messages(messages)

    assert "instance_id=" not in summary
    assert "结构化结果" not in summary


def test_summarize_planned_step_keeps_final_report_and_ids():
    """本步已写出终稿时，正文照旧保留，同时仍带上结构化字段。"""
    from apps.opspilot.metis.llm.common.chat_message import AIMessage, ToolMessage

    instances = json.dumps({"success": True, "data": [{"id": "abc-123", "name": "web-01"}]}, ensure_ascii=False)
    messages = [
        AIMessage(content="", tool_calls=[{"id": "1", "name": "monitor_list_object_instances", "args": {}}]),
        ToolMessage(content=instances, tool_call_id="1", name="monitor_list_object_instances"),
        AIMessage(content="当前主机共 1 台，磁盘使用率正常，未发现异常。"),
    ]

    summary = ToolsNodes._summarize_planned_step_messages(messages)

    assert "磁盘使用率正常" in summary
    assert "instance_id=abc-123" in summary


def test_missing_params_detects_monitor_chinese_empty_param_errors():
    from apps.opspilot.metis.llm.common.tool_failure import is_missing_tool_params_failure

    assert is_missing_tool_params_failure("instance_ids 不能为空") is True
    assert is_missing_tool_params_failure("instance_ids 必须是列表") is True
    assert is_missing_tool_params_failure("metric is required") is True
    assert is_missing_tool_params_failure("缺少必要参数") is True
    # namespace 仍走 K8s 反查重规划，不算用户缺参。
    assert is_missing_tool_params_failure("namespace 不能为空") is False
    # 凭据/权限失败不能被误判成缺参，否则会弹无意义的补参卡。
    assert is_missing_tool_params_failure("401 Unauthorized") is False
    assert is_missing_tool_params_failure("403 Forbidden") is False


def test_planned_step_already_answered_detects_tool_sentence():
    from apps.opspilot.metis.llm.common.chat_message import AIMessage

    answer = "当前时间是 **2026-08-18 17:54:29**（默认时区：Asia/Shanghai）。"
    tool_call = AIMessage(content="", tool_calls=[{"id": "1", "name": "get_current_time", "args": {}}])
    assert ToolsNodes._planned_step_already_answered([tool_call, AIMessage(content=answer)]) is True
    assert ToolsNodes._planned_step_already_answered([tool_call]) is False


def test_plan_is_skills_only_and_step_guidance():
    from apps.opspilot.metis.llm.agent.tool_execution_planner import ToolExecutionPlan, ToolExecutionStep

    skills_only = ToolExecutionPlan(
        goal="查 AD",
        steps=[ToolExecutionStep(objective="跑技能", tools=["__use_skills__"])],
    )
    mixed = ToolExecutionPlan(
        goal="查 AD",
        steps=[ToolExecutionStep(objective="跑技能", tools=["__use_skills__", "shell"])],
    )
    assert ToolsNodes._plan_is_skills_only(skills_only) is True
    assert ToolsNodes._plan_is_skills_only(mixed) is False
    guidance = ToolsNodes._skill_only_step_guidance([{"package_id": "ad-domain-ops"}])
    assert "禁止 echo" in guidance or "禁止" in guidance
    assert "/skills/ad-domain-ops/scripts/" in guidance
    assert "一张表" in guidance
    assert "禁止发明" in guidance
    assert "--help" in guidance
    assert "管道" in guidance
    assert "不要重试" in guidance or "凭据" in guidance


def test_planned_tool_step_guidance_is_policy_not_skill_scan():
    guidance = ToolsNodes._planned_tool_step_guidance()
    assert "【工具执行】" in guidance
    assert "当前不可见的工具" in guidance
    assert "空列表" in guidance
    assert "monitor_list_object_instances" in guidance
    assert "禁止猜测" in guidance
    assert "重规划" in guidance
    assert "request_user_choice" in guidance
    assert "对象类型" in guidance
    assert "查无此实例" in guidance
    assert "已声明" in guidance
    assert "alerts_*" in guidance
    assert "monitor_list_active_alerts" in guidance
    assert "Missing parameters" in guidance
    assert "查不到再查" in guidance
    assert "monitor_list_object_metrics" in guidance
    assert "不要改成类别词" in guidance
    assert "目录里没有的指标名" in guidance
    assert "才是没有数据" in guidance
    assert "instance_ids" in guidance
    assert "禁止用 name" in guidance or "禁止用实例名" in guidance
    assert "负数" in guidance
    assert "不要输出 Markdown 表" in guidance
    assert "禁止降低 lines" in guidance
    assert "execute" not in guidance
    assert "扫技能包" not in guidance
    last = ToolsNodes._planned_tool_step_guidance(is_last_step=True)
    assert "只输出一份报告" in last
    assert "不要套「# RCA 报告」" in last
    assert "必须以「# RCA 报告」" not in last
    assert "异常对象清单必须是 Markdown 表" not in last
    assert "只保留一张表" in last
    assert "不是告警 RCA" in last
    assert "调查结论" in last
    assert "关键证据确认" in last
    assert "时间窗" in last
    assert "last_restart_time" in last
    assert "last_state" in last
    assert "previous" in last
    assert "不要输出 Markdown 表" not in last
    mid = ToolsNodes._planned_tool_step_guidance()
    assert "调查结论" in mid
    assert "一两句话" in mid


def test_bounded_log_field_collapses_newlines_and_truncates():
    assert _bounded_log_field("查询\n指标\r\n") == "查询 指标"
    assert _bounded_log_field("") == "-"
    assert len(_bounded_log_field("x" * 200)) == 120
    assert _missing_params_log_args("查询\n指标", "thread-1") == (
        "查询 指标",
        "MissingToolParams",
        "missing_params",
        "thread-1",
    )


def test_planned_tool_step_guidance_alert_rca_keeps_report_template():
    last = ToolsNodes._planned_tool_step_guidance(
        is_last_step=True,
        user_message="告警：Unhealthy 检测到异常\nReadiness probe failed",
        agent_system_prompt="你是 Kubernetes 集群 RCA 助手。\n## 告警怎么读\n## 输出格式\n# RCA 报告\n",
    )
    assert "必须以「# RCA 报告」" in last
    assert "写完整 Markdown" in last
    assert "写完整中文 Markdown" not in last
    assert "事件概述" in last
    assert "对象在当前集群不可见" in last
    assert "异常对象清单" in last
    assert "根因分析" in last
    assert "修复建议" in last
    assert "待确认项" in last
    assert "第一行" in last
    summary = ToolsNodes._planned_summary_guidance(
        user_message="告警：Unhealthy 检测到异常",
        agent_system_prompt="你是 Kubernetes 集群 RCA 助手。\n## 告警怎么读\n",
    )
    assert "必须以「# RCA 报告」" in summary
    assert "对象在当前集群不可见" in summary


def test_planned_tool_step_guidance_restart_reason_forbids_rca_template():
    question = "分析下pod gateway-proxy-7d4bc9778-tczng的重启原因，所属namespace：production"
    last = ToolsNodes._planned_tool_step_guidance(
        is_last_step=True,
        user_message=question,
        agent_system_prompt="你是 Kubernetes Pod 重启原因分析助手。",
    )
    assert "重启原因报告" in last
    assert "时间基准" in last
    assert "对象与结论" in last
    assert "禁止写「# RCA 报告」" in last
    assert "必须以「# RCA 报告」" not in last
    assert "collect_pod_restart_evidence" in last
    summary = ToolsNodes._planned_summary_guidance(
        user_message=question,
        agent_system_prompt="你是 Kubernetes Pod 重启原因分析助手。",
    )
    assert "重启原因报告" in summary
    assert "禁止写「# RCA 报告」" in summary
    assert "必须以「# RCA 报告」" not in summary


def test_skill_only_step_guidance_lists_real_scripts(tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "ad_search.py").write_text("# search\n", encoding="utf-8")
    (scripts / "_lib.py").write_text("# private\n", encoding="utf-8")
    guidance = ToolsNodes._skill_only_step_guidance(
        [{"package_id": "ad-domain-ops", "extracted_root": tmp_path}],
    )
    assert "python3 /skills/ad-domain-ops/scripts/ad_search.py" in guidance
    assert "_lib.py" not in guidance
    assert "query_users.py" not in guidance


def test_authored_package_without_scripts_does_not_invent_a_path(tmp_path):
    guidance = ToolsNodes._skill_only_step_guidance(
        [{"package_id": "disk", "source_type": "conversation", "extracted_root": tmp_path}],
    )
    assert "这份没有脚本" in guidance
    assert "<脚本>" not in guidance
