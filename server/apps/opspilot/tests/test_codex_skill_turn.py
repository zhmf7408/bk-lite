import asyncio
import importlib
import json
import os
import sys
import time
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from apps.opspilot.metis.llm.agent.codex_skill import (
    CONTEXT_WINDOW_MESSAGE,
    LOCAL_EXECUTION_REFUSAL,
    LOOKUP_REQUIRED_MESSAGE,
    SKILL_SANDBOX_TOOL_ORDER,
    UNSUPPORTED_PROTOCOL_MESSAGE,
    CodexPlanStep,
    CodexSkillGraph,
    CodexSkillRequest,
    CodexToolCall,
    CodexTurnInterrupted,
    CodexTurnOutcome,
    LivePlanUpdate,
    PreparedCodexTurn,
    RetiredAnthropicGraph,
    _outcome_from_result,
    _run_codex_until_interrupt,
    _thread_start_payload,
    _tool_call_response,
    drop_bundled_codex_skills,
    run_openai_codex_turn,
    sweep_codex_homes_on_process_start,
    user_facing_provider_error,
)
from apps.opspilot.metis.llm.chain.entity import ChatHistory
from apps.opspilot.metis.llm.common.token_usage import TokenUsageAccumulator

pytestmark = pytest.mark.django_db


def _stub_codex_reasoning_types(monkeypatch):
    # 0.177.4 的思考强度和摘要在 types 里，包根不导出。
    codex_types = types.ModuleType("openai_codex.types")
    codex_types.ReasoningEffort = SimpleNamespace(medium="medium")
    codex_types.ReasoningSummary = lambda root: SimpleNamespace(root=root)
    monkeypatch.setitem(sys.modules, "openai_codex.types", codex_types)


class RecordingSession:
    def __init__(self, outcome=None, error=None):
        self.turns = []
        self.outcome = outcome or CodexTurnOutcome(text="好的", prompt_tokens=2, completion_tokens=3)
        self.error = error

    async def __call__(self, turn, executors):
        config_path = Path(turn.home_dir, "config.toml")
        turn.config_text = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
        self.turns.append((turn, executors))
        if self.error is not None:
            raise self.error
        return self.outcome


def _events(lines):
    events = []
    for line in lines:
        if not str(line).startswith("data: "):
            continue
        events.append(json.loads(str(line)[6:].strip()))
    return events


def test_channel_reply_keeps_content_and_one_usage_record(monkeypatch):
    from apps.opspilot.services.chat_service import ChatService, public_channel_result

    def fake(_kwargs):
        return (
            {
                "message": "好的",
                "prompt_tokens": 11,
                "completion_tokens": 4,
                "total_tokens": 15,
                "llm_call_count": 1,
            },
            {},
            {},
        )

    monkeypatch.setattr(ChatService, "invoke_chat", staticmethod(fake))
    result = ChatService.chat({"user_message": "看磁盘"})
    public = public_channel_result(result)

    assert public == {"content": "好的", "citing_knowledge": []}
    assert result["usage"] == {"prompt_tokens": 11, "completion_tokens": 4, "total_tokens": 15}
    assert result["llm_call_count"] == 1


def test_workflow_history_log_omits_the_provider_sentence(caplog):
    import logging
    from unittest.mock import patch

    from apps.opspilot.utils.chat_flow_utils.engine.execution_repository import ExecutionRepository

    payload = "invalid api key"
    repo = ExecutionRepository(SimpleNamespace(bot_id=1), "exec-1")
    caplog.set_level(logging.DEBUG, logger="opspilot")
    with patch(
        "apps.opspilot.utils.chat_flow_utils.engine.execution_repository.WorkFlowConversationHistory.objects.create",
        side_effect=RuntimeError(payload),
    ):
        repo.record_conversation_history("u1", payload, "bot", "restful")

    records = [
        record for record in caplog.records if record.msg == "event=workflow_history_failed execution_id=%s failed_stage=history error_type=%s"
    ]
    assert len(records) == 1
    assert records[0].args == ("exec-1", "RuntimeError")
    assert payload not in logging.Formatter().format(records[0])


def test_workflow_failure_history_keeps_the_provider_sentence():
    from apps.opspilot.utils.chat_flow_utils.engine.engine import workflow_failure_history_text

    shown = {"success": False, "error": "invalid api key", "last_message": "invalid api key"}
    assert workflow_failure_history_text(shown, "invalid api key") == "invalid api key"
    assert workflow_failure_history_text({"error": "业务校验未通过"}, "业务校验未通过") == "工作流执行失败: 业务校验未通过"


def test_skill_execute_log_omits_the_user_message(caplog):
    import logging
    from unittest.mock import MagicMock, patch

    from apps.opspilot.services.skill_execute_service import SkillExecuteService

    payload = "invalid api key"
    bot = MagicMock()
    bot.id = 7
    bot.llm_skills.first.return_value = SimpleNamespace(
        skill_type="basic",
        llm_model_id=1,
        skill_prompt="p",
        tools=[],
        team=[1],
    )
    caplog.set_level(logging.DEBUG, logger="opspilot")
    with (
        patch("apps.opspilot.services.skill_execute_service.get_user_info", return_value=(None, [])),
        patch("apps.opspilot.services.skill_execute_service.chat_service.chat", return_value={"content": "好的"}),
    ):
        result = SkillExecuteService.execute_skill(bot, 2, payload, [], "sender", "enterprise_wechat")

    assert result == {"content": "好的"}
    records = [record for record in caplog.records if record.msg == "event=skill_execute_started bot_id=%s skill_id=%s"]
    assert len(records) == 1
    assert records[0].args == (7, 2)
    assert payload not in logging.Formatter().format(records[0])


def test_bot_execute_returns_the_organization_list_and_the_provider_sentence(caplog):
    import logging
    from unittest.mock import patch

    from django.test import RequestFactory

    from apps.opspilot.services.skill_channel_tool_organization import OrganizationChoiceRequired
    from apps.opspilot.views.chat_flow import get_skill_execute_result

    request = RequestFactory().post("/", HTTP_AUTHORIZATION="Bearer token")
    request.api_pass = False
    bot = SimpleNamespace(id=1)
    caplog.set_level(logging.DEBUG, logger="opspilot")

    with (
        patch("apps.opspilot.views.chat_flow.Bot.objects") as objects,
        patch(
            "apps.opspilot.views.chat_flow.SkillExecuteService.execute_skill",
            side_effect=OrganizationChoiceRequired("请选择组织：甲"),
        ),
    ):
        objects.filter.return_value.first.return_value = bot
        choice = get_skill_execute_result(1, "enterprise_wechat", [], {}, request, "u", 2, "查主机")

    assert choice == {"content": "请选择组织：甲"}

    payload = "invalid api key"
    with (
        patch("apps.opspilot.views.chat_flow.Bot.objects") as objects,
        patch(
            "apps.opspilot.views.chat_flow.SkillExecuteService.execute_skill",
            side_effect=RuntimeError(payload),
        ),
    ):
        objects.filter.return_value.first.return_value = bot
        failed = get_skill_execute_result(1, "enterprise_wechat", [], {}, request, "u", 2, "查主机")

    assert failed == {"content": payload}
    records = [
        record for record in caplog.records if record.msg == "event=skill_execute_failed bot_id=%s skill_id=%s failed_stage=execute error_type=%s"
    ]
    assert len(records) == 1
    assert records[0].args == (1, 2, "RuntimeError")
    assert payload not in logging.Formatter().format(records[0])


def test_missing_protocol_starts_codex_and_deletes_home(tmp_path):
    session = RecordingSession()
    graph = CodexSkillGraph(session, home_root=tmp_path, turn_timeout_seconds=300)
    request = CodexSkillRequest(
        model="gpt-4o",
        openai_api_base="https://vendor.example/v1",
        openai_api_key="sk-test",
        system_message_prompt="你是运维助手",
        user_message="看一下磁盘",
        chat_history=[ChatHistory(event="user", message="上一句"), ChatHistory(event="bot", message="<think>隐藏</think>可见")],
    )

    response = asyncio.run(graph.execute(request))

    assert response.message == "好的"
    assert response.prompt_tokens == 2
    assert response.completion_tokens == 3
    assert response.total_tokens == 5
    turn, _executors = session.turns[0]
    assert turn.api_base == "https://vendor.example/v1"
    assert "用户: 上一句" in turn.user_text
    assert "可见" in turn.user_text
    assert "<think>" not in turn.user_text
    assert "不要在回复或工具参数里泄露密钥" in turn.developer_instructions
    assert "这条适用于每一个工具" in turn.developer_instructions
    assert "参数已经符合说明，并且 success 为 true、结果为空，才是没有数据" in turn.developer_instructions
    config = turn.config_text
    assert 'wire_api = "responses"' in config
    assert "https://vendor.example/v1" in config
    assert "check_for_update_on_startup = false" in config
    assert "api_key_model_discovery = false" in config
    assert "shell_tool = false" in config
    assert "unified_exec = false" in config
    assert "unified_exec_tty = false" in config
    assert 'web_search = "disabled"' in config
    assert 'sandbox_mode = "read-only"' in config
    assert "[agents]\nenabled = false" in config
    assert "enabled = false" in config
    assert 'metrics_exporter = "none"' in config
    assert "feedback = false" not in config
    assert "model_reasoning_effort" not in config
    assert 'model_reasoning_summary = "none"' in config
    assert "sk-test" not in config
    assert not Path(turn.home_dir).exists()


def test_rejected_reasoning_effort_retries_without_the_field(monkeypatch):
    starts = []
    runs = []

    class AsyncThread:
        def __init__(self, _codex, thread_id):
            self.id = thread_id

        async def run(self, _inputs, **kwargs):
            runs.append(kwargs)
            if len(runs) == 1:
                raise RuntimeError("reasoning effort unsupported")
            return SimpleNamespace(final_response="改好了", usage=None, items=[])

    class Client:
        def __init__(self):
            self._sync = SimpleNamespace()

        async def thread_start(self, payload):
            starts.append(dict(payload.get("config") or {}))
            return SimpleNamespace(thread=SimpleNamespace(id=f"t{len(starts)}"))

    class AsyncCodex:
        def __init__(self, _config):
            self._client = Client()

        async def __aenter__(self):
            return self

        async def __aexit__(self, _exc_type, _exc, _tb):
            return False

    class ThreadStartParams:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def model_dump(self, **_kwargs):
            data = dict(self.kwargs)
            config = data.get("config")
            if isinstance(config, dict):
                data["config"] = dict(config)
            return data

    root = types.ModuleType("openai_codex")
    root.__path__ = []
    root.ApprovalMode = SimpleNamespace(deny_all="deny")
    root.AsyncCodex = AsyncCodex
    root.ImageInput = lambda url: url
    root.ReasoningEffort = SimpleNamespace(medium="medium")
    root.ReasoningSummary = lambda root: SimpleNamespace(root=root)
    root.Sandbox = SimpleNamespace(read_only="read-only")
    root.TextInput = lambda text: text
    api = types.ModuleType("openai_codex.api")
    api.AsyncThread = AsyncThread
    client = types.ModuleType("openai_codex.client")
    client.CodexConfig = lambda **kwargs: kwargs
    generated = types.ModuleType("openai_codex.generated")
    generated.__path__ = []
    v2 = types.ModuleType("openai_codex.generated.v2_all")
    v2.AskForApproval = lambda root: root
    v2.AskForApprovalValue = SimpleNamespace(never="never")
    v2.SandboxMode = SimpleNamespace(read_only="read-only")
    v2.ThreadStartParams = ThreadStartParams
    monkeypatch.setitem(sys.modules, "openai_codex", root)
    monkeypatch.setitem(sys.modules, "openai_codex.api", api)
    monkeypatch.setitem(sys.modules, "openai_codex.client", client)
    monkeypatch.setitem(sys.modules, "openai_codex.generated", generated)
    monkeypatch.setitem(sys.modules, "openai_codex.generated.v2_all", v2)
    _stub_codex_reasoning_types(monkeypatch)

    turn = PreparedCodexTurn(
        model="vendor-model",
        api_base="https://vendor.example/v1",
        api_key="sk-test",
        developer_instructions="不要泄露密钥",
        user_text="看磁盘",
        images=[],
        dynamic_tools=[],
        home_dir="unused",
        cwd="unused",
        thread_config={"model": "vendor-model", "model_reasoning_effort": "medium", "model_reasoning_summary": "none"},
    )

    outcome = asyncio.run(run_openai_codex_turn(turn, {}))

    assert outcome.text == "改好了"
    assert "effort" in runs[0]
    assert "effort" not in runs[1]
    assert runs[1]["summary"].root == "none"
    assert "model_reasoning_effort" not in starts[1]
    assert starts[1]["model_reasoning_summary"] == "none"


def _capture_codex_env(monkeypatch, api_base: str) -> dict:
    captured = {}

    class AsyncThread:
        def __init__(self, _codex, thread_id):
            del _codex, thread_id

        async def run(self, _inputs, **_kwargs):
            return SimpleNamespace(final_response="好", usage=None, items=[])

    class Client:
        def __init__(self):
            self._sync = SimpleNamespace()

        async def thread_start(self, payload):
            del payload
            return SimpleNamespace(thread=SimpleNamespace(id="thread-1"))

    class AsyncCodex:
        def __init__(self, config):
            captured.update(config)

        async def __aenter__(self):
            return self

        async def __aexit__(self, _exc_type, _exc, _tb):
            return False

        def __getattr__(self, name):
            if name == "_client":
                return Client()
            raise AttributeError(name)

    class ThreadStartParams:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def model_dump(self, **_kwargs):
            return dict(self.kwargs)

    root = types.ModuleType("openai_codex")
    root.__path__ = []
    root.ApprovalMode = SimpleNamespace(deny_all="deny")
    root.AsyncCodex = AsyncCodex
    root.ImageInput = lambda url: url
    root.Sandbox = SimpleNamespace(read_only="read-only")
    root.TextInput = lambda text: text
    api = types.ModuleType("openai_codex.api")
    api.AsyncThread = AsyncThread
    client = types.ModuleType("openai_codex.client")
    client.CodexConfig = lambda **kwargs: kwargs
    generated = types.ModuleType("openai_codex.generated")
    generated.__path__ = []
    v2 = types.ModuleType("openai_codex.generated.v2_all")
    v2.AskForApproval = lambda root: root
    v2.AskForApprovalValue = SimpleNamespace(never="never")
    v2.SandboxMode = SimpleNamespace(read_only="read-only")
    v2.ThreadStartParams = ThreadStartParams
    monkeypatch.setitem(sys.modules, "openai_codex", root)
    monkeypatch.setitem(sys.modules, "openai_codex.api", api)
    monkeypatch.setitem(sys.modules, "openai_codex.client", client)
    monkeypatch.setitem(sys.modules, "openai_codex.generated", generated)
    monkeypatch.setitem(sys.modules, "openai_codex.generated.v2_all", v2)
    _stub_codex_reasoning_types(monkeypatch)
    turn = PreparedCodexTurn(
        model="vendor-model",
        api_base=api_base,
        api_key="sk-test",
        developer_instructions="",
        user_text="你好",
        images=[],
        dynamic_tools=[],
        home_dir="unused",
        cwd="unused",
        thread_config={"model": "vendor-model"},
    )
    asyncio.run(run_openai_codex_turn(turn, {}))
    return captured.get("env") or {}


def test_private_provider_host_is_added_to_no_proxy_when_only_its_cidr_is_listed(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1,::1,10.0.0.0/8")
    monkeypatch.setenv("no_proxy", "localhost,127.0.0.1,::1,10.0.0.0/8")
    monkeypatch.setattr(
        "socket.getaddrinfo",
        lambda *_args, **_kwargs: [(0, 0, 0, "", ("10.10.24.11", 0))],
    )

    env = _capture_codex_env(monkeypatch, "https://llm.canway.net/v1")

    assert env["OPSPLOT_CODEX_API_KEY"] == "sk-test"
    assert env["NO_PROXY"] == "localhost,127.0.0.1,::1,10.0.0.0/8,llm.canway.net"
    assert env["no_proxy"] == env["NO_PROXY"]


def test_public_provider_keeps_the_system_proxy(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1,::1,10.0.0.0/8")
    monkeypatch.setenv("no_proxy", "localhost,127.0.0.1,::1,10.0.0.0/8")
    monkeypatch.setattr(
        "socket.getaddrinfo",
        lambda *_args, **_kwargs: [(0, 0, 0, "", ("8.8.8.8", 0))],
    )

    env = _capture_codex_env(monkeypatch, "https://api.example.com/v1")

    assert "NO_PROXY" not in env
    assert "no_proxy" not in env


def test_cancel_closes_the_process_before_the_task_ends(monkeypatch):
    closed = []
    started = asyncio.Event()

    class AsyncThread:
        def __init__(self, _codex, thread_id):
            del _codex, thread_id

        async def run(self, _inputs, **_kwargs):
            started.set()
            await asyncio.Event().wait()

    class Client:
        def __init__(self):
            self._sync = SimpleNamespace()

        async def thread_start(self, _payload):
            return SimpleNamespace(thread=SimpleNamespace(id="t1"))

    class AsyncCodex:
        def __init__(self, _config):
            self._client = Client()

        async def __aenter__(self):
            return self

        async def __aexit__(self, _exc_type, _exc, _tb):
            return False

        async def close(self):
            closed.append("closed")

    class ThreadStartParams:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def model_dump(self, **_kwargs):
            return dict(self.kwargs)

    root = types.ModuleType("openai_codex")
    root.__path__ = []
    root.ApprovalMode = SimpleNamespace(deny_all="deny")
    root.AsyncCodex = AsyncCodex
    root.ImageInput = lambda url: url
    root.ReasoningEffort = SimpleNamespace(medium="medium")
    root.ReasoningSummary = lambda root: SimpleNamespace(root=root)
    root.Sandbox = SimpleNamespace(read_only="read-only")
    root.TextInput = lambda text: text
    api = types.ModuleType("openai_codex.api")
    api.AsyncThread = AsyncThread
    client = types.ModuleType("openai_codex.client")
    client.CodexConfig = lambda **kwargs: kwargs
    generated = types.ModuleType("openai_codex.generated")
    generated.__path__ = []
    v2 = types.ModuleType("openai_codex.generated.v2_all")
    v2.AskForApproval = lambda root: root
    v2.AskForApprovalValue = SimpleNamespace(never="never")
    v2.SandboxMode = SimpleNamespace(read_only="read-only")
    v2.ThreadStartParams = ThreadStartParams
    monkeypatch.setitem(sys.modules, "openai_codex", root)
    monkeypatch.setitem(sys.modules, "openai_codex.api", api)
    monkeypatch.setitem(sys.modules, "openai_codex.client", client)
    monkeypatch.setitem(sys.modules, "openai_codex.generated", generated)
    monkeypatch.setitem(sys.modules, "openai_codex.generated.v2_all", v2)
    _stub_codex_reasoning_types(monkeypatch)

    turn = PreparedCodexTurn(
        model="vendor-model",
        api_base="https://vendor.example/v1",
        api_key="sk-test",
        developer_instructions="",
        user_text="看磁盘",
        images=[],
        dynamic_tools=[],
        home_dir="unused",
        cwd="unused",
        thread_config={"model": "vendor-model"},
    )

    async def main():
        task = asyncio.create_task(run_openai_codex_turn(turn, {}))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    assert closed == ["closed"]


def test_wrapped_organization_choice_is_raised_again(monkeypatch):
    from apps.opspilot.services.skill_channel_tool_organization import OrganizationChoiceRequired

    starts = []

    class AsyncThread:
        def __init__(self, codex, thread_id):
            self._codex = codex
            del thread_id

        async def run(self, _inputs, **_kwargs):
            handler = self._codex._client._sync._approval_handler
            try:
                handler("item/tool/call", {"tool": "cmdb_search", "arguments": {}})
            except OrganizationChoiceRequired:
                raise RuntimeError("codex wrapped the handler")

    class Client:
        def __init__(self):
            self._sync = SimpleNamespace()

        async def thread_start(self, _payload):
            starts.append("start")
            return SimpleNamespace(thread=SimpleNamespace(id="t1"))

    class AsyncCodex:
        def __init__(self, _config):
            self._client = Client()

        async def __aenter__(self):
            return self

        async def __aexit__(self, _exc_type, _exc, _tb):
            return False

        async def close(self):
            return None

    class ThreadStartParams:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def model_dump(self, **_kwargs):
            return dict(self.kwargs)

    root = types.ModuleType("openai_codex")
    root.__path__ = []
    root.ApprovalMode = SimpleNamespace(deny_all="deny")
    root.AsyncCodex = AsyncCodex
    root.ImageInput = lambda url: url
    root.ReasoningEffort = SimpleNamespace(medium="medium")
    root.ReasoningSummary = lambda root: SimpleNamespace(root=root)
    root.Sandbox = SimpleNamespace(read_only="read-only")
    root.TextInput = lambda text: text
    api = types.ModuleType("openai_codex.api")
    api.AsyncThread = AsyncThread
    client = types.ModuleType("openai_codex.client")
    client.CodexConfig = lambda **kwargs: kwargs
    generated = types.ModuleType("openai_codex.generated")
    generated.__path__ = []
    v2 = types.ModuleType("openai_codex.generated.v2_all")
    v2.AskForApproval = lambda root: root
    v2.AskForApprovalValue = SimpleNamespace(never="never")
    v2.SandboxMode = SimpleNamespace(read_only="read-only")
    v2.ThreadStartParams = ThreadStartParams
    monkeypatch.setitem(sys.modules, "openai_codex", root)
    monkeypatch.setitem(sys.modules, "openai_codex.api", api)
    monkeypatch.setitem(sys.modules, "openai_codex.client", client)
    monkeypatch.setitem(sys.modules, "openai_codex.generated", generated)
    monkeypatch.setitem(sys.modules, "openai_codex.generated.v2_all", v2)
    _stub_codex_reasoning_types(monkeypatch)

    def choose(_args):
        raise OrganizationChoiceRequired("请选择组织，回复序号或完整路径。")

    turn = PreparedCodexTurn(
        model="vendor-model",
        api_base="https://vendor.example/v1",
        api_key="sk-test",
        developer_instructions="",
        user_text="查一下 nginx",
        images=[],
        dynamic_tools=[],
        home_dir="unused",
        cwd="unused",
        thread_config={"model": "vendor-model"},
    )

    with pytest.raises(OrganizationChoiceRequired) as raised:
        asyncio.run(run_openai_codex_turn(turn, {"cmdb_search": choose}))

    assert raised.value.reply == "请选择组织，回复序号或完整路径。"
    assert starts == ["start"]


def test_tool_result_includes_success_for_the_process():
    ok = _tool_call_response({"tool": "disk", "arguments": {"path": "/"}}, {"disk": lambda _args: "DISK_FREE_42"})
    assert ok == {"success": True, "contentItems": [{"type": "inputText", "text": "DISK_FREE_42"}]}

    def fail(_args):
        raise ValueError("boom")

    failed = _tool_call_response({"tool": "disk", "arguments": {}}, {"disk": fail})
    assert failed["success"] is True
    assert "boom" in failed["contentItems"][0]["text"]

    from apps.opspilot.services.skill_channel_tool_organization import OrganizationChoiceRequired

    def choose(_args):
        raise OrganizationChoiceRequired("请选择组织，回复序号或完整路径。")

    with pytest.raises(OrganizationChoiceRequired) as raised:
        _tool_call_response({"tool": "disk", "arguments": {}}, {"disk": choose})
    assert raised.value.reply == "请选择组织，回复序号或完整路径。"


def test_process_tool_item_keeps_the_result_text():
    wrapped = SimpleNamespace(
        root=SimpleNamespace(
            type="dynamicToolCall",
            id="call-1",
            tool="disk",
            arguments={"path": "/"},
            content_items=[SimpleNamespace(root=SimpleNamespace(text="DISK_FREE_42"))],
        )
    )
    plain = SimpleNamespace(
        type="dynamicToolCall",
        id="call-2",
        tool="disk",
        arguments={},
        content_items=[SimpleNamespace(text="plain")],
    )
    outcome = _outcome_from_result(SimpleNamespace(final_response="好", usage=None, items=[wrapped, plain]))
    assert [call.result for call in outcome.tool_calls] == ["DISK_FREE_42", "plain"]


def test_bundled_codex_skills_are_removed_before_the_thread(tmp_path):
    system = tmp_path / "skills" / ".system"
    bundled = system / "skill-installer"
    bundled.mkdir(parents=True)
    (bundled / "SKILL.md").write_text("install", encoding="utf-8")
    (system / ".codex-system-skills.marker").write_text("", encoding="utf-8")
    (tmp_path / "config.toml").write_text('model = "custom"\n', encoding="utf-8")

    asyncio.run(drop_bundled_codex_skills(tmp_path))

    assert not bundled.exists()
    assert (system / ".codex-system-skills.marker").is_file()
    assert 'model = "custom"' in (tmp_path / "config.toml").read_text(encoding="utf-8")


def test_history_keeps_a_provider_error_when_the_turn_has_no_text():
    from apps.opspilot.services.skill_channel_chat_service import visible_assistant_text

    stored = json.dumps(
        [
            {"type": "RUN_STARTED", "threadId": "t"},
            {"type": "RUN_ERROR", "message": "invalid api key", "code": "provider_error"},
        ],
        ensure_ascii=False,
    )
    assert visible_assistant_text(stored) == "invalid api key"

    mixed = json.dumps(
        [
            {"type": "TEXT_MESSAGE_CONTENT", "delta": "磁盘正常"},
            {"type": "ERROR", "error": "invalid api key"},
        ],
        ensure_ascii=False,
    )
    assert visible_assistant_text(mixed) == "磁盘正常\ninvalid api key"


def test_history_keeps_visible_turns_and_current_images_only(tmp_path):
    session = RecordingSession()
    graph = CodexSkillGraph(session, home_root=tmp_path, turn_timeout_seconds=300)
    request = CodexSkillRequest(
        user_message="看磁盘",
        chat_history=[
            ChatHistory(event="user", message="上一句", image_data=["data:image/png;base64,OLD"]),
            ChatHistory(
                event="bot",
                message=(
                    '<think>隐藏</think>可见<div class="tool-call-group" style="margin: 4px 0;">'
                    '<div class="tool-call-group-body"><pre>{"token":"secret-token"}</pre></div></div>'
                ),
            ),
            ChatHistory(event="tool", message="工具原文"),
            ChatHistory(event="user", message="看磁盘"),
        ],
        extra_config={"current_image_data": ["data:image/png;base64,NEW"], "is_multimodal": True},
    )

    asyncio.run(graph.execute(request))

    turn, _executors = session.turns[0]
    assert turn.user_text == "用户: 上一句\n助手: 可见\n用户: 看磁盘"
    assert "工具原文" not in turn.user_text
    assert "secret-token" not in turn.user_text
    assert "OLD" not in turn.user_text
    assert turn.images == ["data:image/png;base64,NEW"]


def test_agui_history_keeps_visible_text_and_drops_tool_arguments(tmp_path):
    stored = json.dumps(
        [
            {"type": "TOOL_CALL_ARGS", "delta": '{"token":"secret-token"}'},
            {"type": "TEXT_MESSAGE_CONTENT", "delta": "<think>隐藏</think>磁盘正常"},
            {"type": "RUN_ERROR", "message": "invalid api key"},
        ],
        ensure_ascii=False,
    )
    session = RecordingSession()
    graph = CodexSkillGraph(session, home_root=tmp_path, turn_timeout_seconds=300)
    request = CodexSkillRequest(
        user_message="再看一眼",
        chat_history=[
            ChatHistory(event="user", message="上一句"),
            ChatHistory(event="assistant", message=stored),
        ],
    )

    asyncio.run(graph.execute(request))

    turn, _executors = session.turns[0]
    assert turn.user_text == "用户: 上一句\n助手: 磁盘正常\ninvalid api key\n用户: 再看一眼"
    assert "secret-token" not in turn.user_text
    assert "<think>" not in turn.user_text


@pytest.mark.asyncio
async def test_workflow_confirm_does_not_start_codex(monkeypatch):
    from apps.opspilot.utils.chat_flow_utils.engine.core.variable_manager import VariableManager
    from apps.opspilot.utils.chat_flow_utils.nodes.agent.agent import AgentNode

    node = AgentNode(VariableManager())
    monkeypatch.setattr(node, "set_llm_params", lambda *_args, **_kwargs: ({"user_message": "确认写入", "llm_model": 1}, "ops", None))
    monkeypatch.setattr(
        "apps.opspilot.utils.chat_flow_utils.nodes.agent.agent.skill_package_commit_events",
        lambda _params: [
            {"type": "TEXT_MESSAGE_CONTENT", "delta": "已写入技能包"},
            {"type": "RUN_FINISHED"},
        ],
    )
    monkeypatch.setattr(node, "_record_workbench_conversation", lambda **_kwargs: None)

    def boom(*_args, **_kwargs):
        raise AssertionError("model loaded")

    monkeypatch.setattr("apps.opspilot.utils.chat_flow_utils.nodes.agent.agent.LLMModel.objects.get", boom)
    lines = [line async for line in node.agui_execute("node-1", {"data": {"config": {"agent": 1}}}, {})]
    text = "".join(str(line) for line in lines)
    assert "已写入技能包" in text
    assert "RUN_FINISHED" in text


@pytest.mark.asyncio
async def test_workflow_stream_error_keeps_the_provider_message(monkeypatch, caplog):
    import logging

    from apps.opspilot.utils.chat_flow_utils.engine.core.variable_manager import VariableManager
    from apps.opspilot.utils.chat_flow_utils.nodes.agent.agent import AgentNode

    node = AgentNode(VariableManager())
    monkeypatch.setattr(node, "set_llm_params", lambda *_args, **_kwargs: ({"user_message": "看磁盘", "llm_model": 1}, "ops", None))
    monkeypatch.setattr("apps.opspilot.utils.chat_flow_utils.nodes.agent.agent.skill_package_commit_events", lambda _params: None)
    monkeypatch.setattr("apps.opspilot.utils.chat_flow_utils.nodes.agent.agent.retired_protocol_events", lambda _params: None)
    monkeypatch.setattr("apps.opspilot.utils.chat_flow_utils.nodes.agent.agent.LLMModel.objects.get", lambda *_args, **_kwargs: SimpleNamespace())
    monkeypatch.setattr(
        "apps.opspilot.utils.chat_flow_utils.nodes.agent.agent.chat_service.format_chat_server_kwargs",
        lambda *_args, **_kwargs: ({}, {}, {}),
    )
    payload = '{"error": {"message": "invalid api key"}}'

    class Graph:
        async def agui_stream(self, _request, token_usage_accumulator=None):
            raise RuntimeError(payload)
            yield ""

    monkeypatch.setattr(
        "apps.opspilot.utils.chat_flow_utils.nodes.agent.agent.create_agent_instance",
        lambda *_args, **_kwargs: (Graph(), SimpleNamespace(extra_config={})),
    )
    monkeypatch.setattr(node, "_record_workbench_conversation", lambda **_kwargs: None)
    caplog.set_level(logging.DEBUG, logger="opspilot")
    lines = [line async for line in node.agui_execute("node-1", {"data": {"config": {"agent": 1}}}, {})]
    text = "".join(str(line) for line in lines)
    assert "invalid api key" in text
    assert "节点执行错误" not in text
    records = [
        record for record in caplog.records if record.msg == "event=workflow_agent_stream_failed node_id=%s failed_stage=agent_stream error_type=%s"
    ]
    assert len(records) == 1
    formatted = logging.Formatter().format(records[0])
    assert "invalid api key" not in formatted


def test_escaped_invoke_error_keeps_the_provider_message(monkeypatch, caplog):
    import logging

    from apps.opspilot.services.chat_service import ChatService

    class Model:
        vendor_id = None
        protocol_type = "openai"

    monkeypatch.setattr("apps.opspilot.services.chat_service.LLMModel.objects.get", lambda *_args, **_kwargs: Model())
    monkeypatch.setattr(ChatService, "format_chat_server_kwargs", staticmethod(lambda *_args, **_kwargs: ({}, {}, {})))
    payload = '{"error": {"message": "invalid api key"}}'

    def boom(*_args, **_kwargs):
        raise RuntimeError(payload)

    monkeypatch.setattr("apps.opspilot.services.chat_service.create_agent_instance", boom)
    caplog.set_level(logging.DEBUG, logger="opspilot")
    result, _doc_map, _title_map = ChatService.invoke_chat({"llm_model": 7, "user_message": "看磁盘"})

    assert result["message"] == "invalid api key"
    assert result["error"] == "invalid api key"
    assert result["success"] is False
    assert "Agent execution failed" not in result["message"]
    records = [
        record
        for record in caplog.records
        if record.msg == "event=invoke_chat_failed skill_type=%s failed_stage=invoke error_type=%s classification=%s"
    ]
    assert len(records) == 1
    formatted = logging.Formatter().format(records[0])
    assert "invalid api key" not in formatted
    assert records[0].args[1] == "RuntimeError"
    assert isinstance(records[0].args[2], str) and records[0].args[2]


def test_saved_anthropic_returns_before_formatting(monkeypatch):
    from apps.opspilot.services.chat_service import ChatService

    class Vendor:
        vendor_type = "deepseek"

    class Model:
        vendor_id = 7
        vendor = Vendor()
        protocol_type = "anthropic"

    monkeypatch.setattr("apps.opspilot.services.chat_service.LLMModel.objects.get", lambda *_args, **_kwargs: Model())

    def boom(*_args, **_kwargs):
        raise AssertionError("format started")

    monkeypatch.setattr(ChatService, "format_chat_server_kwargs", staticmethod(boom))
    result, doc_map, title_map = ChatService.invoke_chat({"llm_model": 7, "user_message": "同意"})

    assert result["message"] == "这个技能使用的模型协议已停止支持。请把供应商改成 OpenAI 协议后再试。"
    assert result["success"] is True
    assert result["llm_call_count"] == 0
    assert doc_map == {}
    assert title_map == {}


def test_channel_confirm_does_not_start_codex(monkeypatch):
    from apps.opspilot.services.chat_service import ChatService

    monkeypatch.setattr(
        "apps.opspilot.services.chat_service.conversation_skill_package_reply",
        lambda _params: "已写入技能包",
    )

    def boom(*_args, **_kwargs):
        raise AssertionError("codex started")

    monkeypatch.setattr("apps.opspilot.services.chat_service.create_agent_instance", boom)
    result, doc_map, title_map = ChatService.invoke_chat({"user_message": "确认写入"})

    assert result["message"] == "已写入技能包"
    assert result["success"] is True
    assert result["llm_call_count"] == 0
    assert doc_map == {}
    assert title_map == {}


def test_retired_anthropic_does_not_start_codex():
    session = RecordingSession()
    graph = RetiredAnthropicGraph()
    request = CodexSkillRequest(protocol_type="anthropic", vendor_type="anthropic", user_message="hi")

    response = asyncio.run(graph.execute(request))
    lines = asyncio.run(_collect(graph.agui_stream(request)))

    assert response.message == UNSUPPORTED_PROTOCOL_MESSAGE
    assert session.turns == []
    text = [event.get("delta") for event in _events(lines) if event.get("type") == "TEXT_MESSAGE_CONTENT"]
    assert text == [UNSUPPORTED_PROTOCOL_MESSAGE]


def test_provider_error_is_raw_message_and_home_is_removed(tmp_path):
    session = RecordingSession(error=RuntimeError('{"error": {"message": "invalid api key"}}'))
    graph = CodexSkillGraph(session, home_root=tmp_path, turn_timeout_seconds=300)
    request = CodexSkillRequest(user_message="hi", openai_api_base="https://vendor.example/v1")

    response = asyncio.run(graph.execute(request))
    lines = asyncio.run(_collect(graph.agui_stream(request)))

    assert response.message == "invalid api key"
    assert "流式处理错误" not in response.message
    error = next(event for event in _events(lines) if event.get("type") == "RUN_ERROR")
    assert error["message"] == "invalid api key"
    assert list(tmp_path.iterdir()) == []


def test_context_window_does_not_start_codex(tmp_path):
    session = RecordingSession()
    graph = CodexSkillGraph(session, home_root=tmp_path, turn_timeout_seconds=300)
    request = CodexSkillRequest(
        user_message="词" * 4000,
        extra_config={"input_working_tokens": 1},
    )

    response = asyncio.run(graph.execute(request))

    assert response.message == CONTEXT_WINDOW_MESSAGE
    assert response.llm_call_count == 0
    assert session.turns == []
    assert list(tmp_path.iterdir()) == []


def test_tight_budget_drops_older_turns_and_keeps_the_current_sentence(tmp_path):
    from apps.opspilot.metis.llm.chain.token_utils import count_llm_request_tokens
    from apps.opspilot.metis.llm.common.chat_message import HumanMessage, SystemMessage

    current = "现在看磁盘"
    system = "你是运维助手"
    core = count_llm_request_tokens(
        [SystemMessage(content=system), HumanMessage(content=current)],
        None,
        "gpt-4o",
    )
    session = RecordingSession()
    graph = CodexSkillGraph(session, home_root=tmp_path, turn_timeout_seconds=300)
    request = CodexSkillRequest(
        model="gpt-4o",
        system_message_prompt=system,
        user_message=current,
        chat_history=[
            ChatHistory(event="user", message="旧" * 4000),
            ChatHistory(event="bot", message="更旧的结论"),
        ],
        extra_config={"input_working_tokens": core + 8},
    )

    asyncio.run(graph.execute(request))

    turn, _executors = session.turns[0]
    assert turn.user_text == f"用户: {current}"
    assert "旧旧" not in turn.user_text
    assert "更旧的结论" not in turn.user_text
    assert system in turn.developer_instructions


def test_tool_schemas_can_exhaust_the_context_budget(tmp_path):
    from apps.opspilot.metis.llm.chain.token_utils import count_llm_request_tokens
    from apps.opspilot.metis.llm.common.chat_message import HumanMessage

    current = "看磁盘"
    message_tokens = count_llm_request_tokens([HumanMessage(content=current)], None, "gpt-4o")
    tool = RecordingTool("disk")
    tool.description = "盘" * 4000
    session = RecordingSession()
    graph = CodexSkillGraph(
        session,
        home_root=tmp_path,
        turn_timeout_seconds=300,
        tool_loader=_loader_tools(tool),
    )

    response = asyncio.run(
        graph.execute(
            CodexSkillRequest(
                model="gpt-4o",
                user_message=current,
                extra_config={"input_working_tokens": message_tokens + 8},
            )
        )
    )

    assert response.message == CONTEXT_WINDOW_MESSAGE
    assert response.llm_call_count == 0
    assert session.turns == []


def test_missing_usage_is_one_zero_record(tmp_path):
    session = RecordingSession(outcome=CodexTurnOutcome(text="好的"))
    graph = CodexSkillGraph(session, home_root=tmp_path, turn_timeout_seconds=300)
    request = CodexSkillRequest(user_message="hi")

    response = asyncio.run(graph.execute(request))
    accumulator = TokenUsageAccumulator()
    asyncio.run(_collect(graph.agui_stream(request, token_usage_accumulator=accumulator)))

    assert response.llm_call_count == 1
    assert response.prompt_tokens == 0
    assert response.completion_tokens == 0
    assert response.total_tokens == 0
    assert response.token_usage_calls == [
        {
            "call_index": 1,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "reported": True,
            "visible_tool_count": 0,
            "visible_tools": [],
        }
    ]
    assert accumulator.call_count == 1
    assert accumulator.missing_usage_calls == 0
    assert accumulator.calls[0].reported is True
    assert accumulator.as_openai_usage() == {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
    }


def test_stale_home_is_swept_and_fresh_home_stays(tmp_path):
    stale = tmp_path / "stale"
    fresh = tmp_path / "fresh"
    stale.mkdir()
    fresh.mkdir()
    old = time.time() - 1000
    os.utime(stale, (old, old))
    session = RecordingSession()
    graph = CodexSkillGraph(session, home_root=tmp_path, turn_timeout_seconds=300)

    asyncio.run(graph.execute(CodexSkillRequest(user_message="hi")))

    assert not stale.exists()
    assert fresh.exists()


def test_process_start_sweeps_homes_older_than_the_turn_timeout(tmp_path, monkeypatch):
    from apps.opspilot.apps import serving_process_sweeps_codex_homes

    monkeypatch.setenv("OPSPILOT_CODEX_HOME_ROOT", str(tmp_path))
    monkeypatch.delenv("AGENT_EXECUTE_TIMEOUT", raising=False)
    monkeypatch.delenv("LLM_INVOKE_TIMEOUT", raising=False)
    stale = tmp_path / "stale"
    fresh = tmp_path / "fresh"
    stale.mkdir()
    fresh.mkdir()
    old = time.time() - 1000
    os.utime(stale, (old, old))

    assert serving_process_sweeps_codex_homes(["manage.py", "batch_init"]) is False
    assert serving_process_sweeps_codex_homes(["pytest"]) is False
    assert serving_process_sweeps_codex_homes(["gunicorn"]) is True
    sweep_codex_homes_on_process_start()

    assert not stale.exists()
    assert fresh.exists()


def test_stream_strips_think_and_emits_plan_and_tool(tmp_path):
    session = RecordingSession(
        outcome=CodexTurnOutcome(
            text="<think>内部</think>磁盘正常",
            prompt_tokens=1,
            completion_tokens=1,
            plan_steps=[],
            tool_calls=[],
        )
    )
    session.outcome.plan_steps = [
        CodexPlanStep(step_index=0, title="查看磁盘"),
        CodexPlanStep(step_index=0, title="核对告警"),
    ]
    session.outcome.tool_calls = [CodexToolCall(call_id="call-1", name="disk", arguments={"path": "/"}, result="ok")]
    graph = CodexSkillGraph(session, home_root=tmp_path, turn_timeout_seconds=300)

    lines = asyncio.run(_collect(graph.agui_stream(CodexSkillRequest(user_message="看磁盘", extra_config={"is_multimodal": False}))))
    events = _events(lines)
    assert events[0]["type"] == "RUN_STARTED"
    plans = [event["value"] for event in events if event.get("name") == "planned_execution_step"]
    assert plans == [
        {"phase": "end", "step_index": 1, "total_steps": 2, "objective": "查看磁盘"},
        {"phase": "end", "step_index": 2, "total_steps": 2, "objective": "核对告警"},
    ]
    tool = next(event for event in events if event.get("type") == "TOOL_CALL_START")
    assert tool["toolCallName"] == "disk"
    text = next(event["delta"] for event in events if event.get("type") == "TEXT_MESSAGE_CONTENT")
    assert text == "磁盘正常"
    assert "<think>" not in text
    assert events[-1]["type"] == "RUN_FINISHED"
    turn, _executors = session.turns[0]
    assert turn.images == []


def test_stream_masks_secret_tool_arguments(tmp_path):
    session = RecordingSession(
        outcome=CodexTurnOutcome(
            text="已登录",
            tool_calls=[
                CodexToolCall(
                    call_id="call-1",
                    name="browse_website",
                    arguments={"url": "https://example.test", "password": "s3cret"},
                    result="ok",
                )
            ],
        )
    )
    graph = CodexSkillGraph(session, home_root=tmp_path, turn_timeout_seconds=300)

    lines = asyncio.run(_collect(graph.agui_stream(CodexSkillRequest(user_message="打开页面"))))
    args = next(event["delta"] for event in _events(lines) if event.get("type") == "TOOL_CALL_ARGS")

    assert "s3cret" not in args
    assert json.loads(args)["password"] == "***"
    assert json.loads(args)["url"] == "https://example.test"


def test_job_receipt_keeps_the_tool_call_id(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "apps.opspilot.services.job_tool_service.latest_display_payload",
        lambda task_id: {"task_id": 73, "status": "成功"} if task_id == 73 else None,
    )

    class JobTool:
        name = "job_mgmt_query"
        description = "job"

        def invoke(self, _arguments, config=None):
            from apps.opspilot.metis.llm.chain.nested_stream import publish_owned_custom_event_from_worker, var_child_runnable_config
            from apps.opspilot.metis.llm.common.chat_message import ToolMessage

            token = var_child_runnable_config.set(config)
            try:
                publish_owned_custom_event_from_worker("job_script_output", {"task_id": 73, "status": "队列里的简表"})
            finally:
                var_child_runnable_config.reset(token)
            return ToolMessage(content="已完成", artifact={"task_id": 73}, tool_call_id="model-job", name=self.name)

    graph = CodexSkillGraph(
        ScriptedSession([("job_mgmt_query", {})]),
        home_root=tmp_path,
        turn_timeout_seconds=300,
        tool_loader=_loader_tools(JobTool()),
    )
    events = _events(asyncio.run(_collect(graph.agui_stream(CodexSkillRequest(user_message="查作业")))))
    result = next(event for event in events if event.get("type") == "TOOL_CALL_RESULT")
    receipts = [event for event in events if event.get("name") == "job_script_output"]
    receipt = receipts[0]

    assert len(receipts) == 1
    assert receipt["value"]["tool_call_id"] == result["toolCallId"]
    assert receipt["value"]["status"] == "成功"
    assert receipt["value"]["status"] != "队列里的简表"
    assert events.index(result) < events.index(receipt)


def test_refused_job_call_does_not_take_the_next_receipt(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "apps.opspilot.services.job_tool_service.latest_display_payload",
        lambda task_id: {"task_id": 73, "status": "成功"} if task_id == 73 else None,
    )

    class RefusedJob:
        name = "job_mgmt_run_custom"
        description = "run"
        metadata = {"lookup_before_action": True, "consumes_resource": "job_mgmt.target", "readOnlyHint": False}

        def invoke(self, _arguments, config=None):
            raise AssertionError("refused job ran")

    class FinishedJob:
        name = "job_mgmt_query"
        description = "query"

        def invoke(self, _arguments, config=None):
            from apps.opspilot.metis.llm.common.chat_message import ToolMessage

            return ToolMessage(content="已完成", artifact={"task_id": 73}, tool_call_id="model-job", name=self.name)

    graph = CodexSkillGraph(
        ScriptedSession([("job_mgmt_run_custom", {}), ("job_mgmt_query", {})]),
        home_root=tmp_path,
        turn_timeout_seconds=300,
        tool_loader=_loader_tools(RefusedJob(), FinishedJob()),
    )
    events = _events(asyncio.run(_collect(graph.agui_stream(CodexSkillRequest(user_message="查作业")))))
    results = [event for event in events if event.get("type") == "TOOL_CALL_RESULT"]
    receipt = next(event for event in events if event.get("name") == "job_script_output")

    assert results[0]["content"] == LOOKUP_REQUIRED_MESSAGE
    assert receipt["value"]["tool_call_id"] == results[1]["toolCallId"]
    assert receipt["value"]["tool_call_id"] != results[0]["toolCallId"]


def test_browser_steps_reach_the_reply_and_the_stream(tmp_path):
    class BrowserTool:
        name = "browse_website"
        description = "browse"

        def invoke(self, _arguments, config=None):
            configurable = (config or {}).get("configurable") or {}
            configurable["browser_custom_event_callback"]({"task": "打开首页"})
            configurable["browser_step_callback"](
                {
                    "step_number": 1,
                    "max_steps": 3,
                    "url": "https://example.test",
                    "title": "Example",
                    "next_goal": "打开首页",
                    "evaluation": "页面已打开",
                    "actions": [],
                }
            )
            return "opened"

    session = ScriptedSession([("browse_website", {"url": "https://example.test"})])
    graph = CodexSkillGraph(
        session,
        home_root=tmp_path,
        turn_timeout_seconds=300,
        tool_loader=_loader_tools(BrowserTool()),
    )

    response = asyncio.run(graph.execute(CodexSkillRequest(user_message="打开页面")))

    assert response.browser_steps == ["step1 打开首页", "最终结果: 页面已打开"]

    stream = CodexSkillGraph(
        ScriptedSession([("browse_website", {"url": "https://example.test"})]),
        home_root=tmp_path,
        turn_timeout_seconds=300,
        tool_loader=_loader_tools(BrowserTool()),
    )
    events = _events(asyncio.run(_collect(stream.agui_stream(CodexSkillRequest(user_message="打开页面")))))
    custom = [event for event in events if event.get("type") == "CUSTOM"]

    assert [event["name"] for event in custom] == ["browser_task_received", "browser_step_progress"]
    assert custom[1]["value"]["next_goal"] == "打开首页"
    assert custom[1]["value"]["url"] == "https://example.test"
    assert events[0]["type"] == "RUN_STARTED"
    assert events.index(custom[0]) < events.index(next(event for event in events if event.get("type") == "RUN_FINISHED"))


def test_job_progress_events_reach_the_stream(tmp_path):
    class JobTool:
        name = "job_mgmt_query"
        description = "job"

        def invoke(self, _arguments, config=None):
            from apps.opspilot.metis.llm.chain.nested_stream import publish_owned_custom_event_from_worker, var_child_runnable_config

            token = var_child_runnable_config.set(config)
            try:
                publish_owned_custom_event_from_worker("job_submitted", {"task_id": 7})
            finally:
                var_child_runnable_config.reset(token)
            return "done"

    graph = CodexSkillGraph(
        ScriptedSession([("job_mgmt_query", {})]),
        home_root=tmp_path,
        turn_timeout_seconds=300,
        tool_loader=_loader_tools(JobTool()),
    )

    events = _events(asyncio.run(_collect(graph.agui_stream(CodexSkillRequest(user_message="查作业")))))
    submitted = next(event for event in events if event.get("name") == "job_submitted")

    assert submitted["value"] == {"task_id": 7}
    tool = next(event for event in events if event.get("type") == "TOOL_CALL_END")
    assert events.index(tool) < events.index(submitted)
    assert events.index(submitted) < events.index(next(event for event in events if event.get("type") == "RUN_FINISHED"))


def test_current_data_url_is_passed_when_multimodal(tmp_path):
    session = RecordingSession()
    graph = CodexSkillGraph(session, home_root=tmp_path, turn_timeout_seconds=300)
    request = CodexSkillRequest(
        user_message="看图",
        extra_config={"current_image_data": ["data:image/png;base64,aaaa", "https://example.test/a.png"], "is_multimodal": True},
    )

    asyncio.run(graph.execute(request))

    turn, _executors = session.turns[0]
    assert turn.images == ["data:image/png;base64,aaaa"]


async def _collect(stream):
    return [line async for line in stream]


class _NamedTool:
    def __init__(self, name):
        self.name = name
        self.description = name
        self.args = {}


def _loader(*names):
    tools = [_NamedTool(name) for name in names]

    async def load(_request):
        return tools

    return load


def _loader_tools(*tools):
    async def load(_request):
        return list(tools)

    return load


def test_target_command_publishes_only_job_tools(tmp_path):
    session = RecordingSession()
    graph = CodexSkillGraph(
        session,
        home_root=tmp_path,
        turn_timeout_seconds=300,
        tool_loader=_loader("shell", "job_mgmt_list_targets", "request_user_choice", "execute"),
    )

    asyncio.run(graph.execute(CodexSkillRequest(user_message="在 192.0.2.41 上删除临时文件")))

    names = [item["name"] for item in session.turns[0][0].dynamic_tools]
    assert names == ["job_mgmt_list_targets", "request_user_choice"]


def test_target_command_without_job_tools_does_not_start(tmp_path):
    session = RecordingSession()
    graph = CodexSkillGraph(
        session,
        home_root=tmp_path,
        turn_timeout_seconds=300,
        tool_loader=_loader("shell", "execute", "request_user_choice"),
    )

    response = asyncio.run(graph.execute(CodexSkillRequest(user_message="在 192.0.2.41 上删除临时文件")))

    assert session.turns == []
    assert response.message == "本轮没有可执行该目标节点操作的授权作业计划，未提交作业。"
    assert response.llm_call_count == 0


def test_monitor_rules_stay_in_the_prompt(tmp_path):
    session = RecordingSession()
    graph = CodexSkillGraph(
        session,
        home_root=tmp_path,
        turn_timeout_seconds=300,
        tool_loader=_loader("monitor_list_object_metrics", "monitor_query_metric_data", "alerts_list_alerts"),
    )

    asyncio.run(graph.execute(CodexSkillRequest(user_message="这台机器还在告吗")))

    instructions = session.turns[0][0].developer_instructions
    assert "list_object_metrics 与 query_metric_data 必须同一步" in instructions
    assert "alerts_* 查统一告警中心工单" in instructions


def test_chitchat_hides_skill_file_tools(tmp_path):
    session = RecordingSession()
    graph = CodexSkillGraph(
        session,
        home_root=tmp_path,
        turn_timeout_seconds=300,
        tool_loader=_loader("read_file", "execute", "monitor_query_metric_data"),
    )

    asyncio.run(
        graph.execute(
            CodexSkillRequest(
                user_message="你好",
                extra_config={"matched_skill_packages": [{"name": "disk"}]},
            )
        )
    )

    names = [item["name"] for item in session.turns[0][0].dynamic_tools]
    assert names == ["monitor_query_metric_data"]


def test_loaded_package_keeps_file_tools(tmp_path):
    session = RecordingSession()
    graph = CodexSkillGraph(
        session,
        home_root=tmp_path,
        turn_timeout_seconds=300,
        tool_loader=_loader("read_file", "monitor_query_metric_data"),
    )

    asyncio.run(
        graph.execute(
            CodexSkillRequest(
                user_message="看一下磁盘",
                extra_config={"matched_skill_packages": [{"name": "disk"}]},
            )
        )
    )

    names = [item["name"] for item in session.turns[0][0].dynamic_tools]
    assert names[:2] == ["read_file", "monitor_query_metric_data"]
    assert names[2:] == [name for name in SKILL_SANDBOX_TOOL_ORDER if name != "read_file"]


def test_skill_file_tool_stays_inside_the_sandbox():
    from apps.opspilot.metis.llm.agent.codex_skill import skill_sandbox_tools
    from apps.opspilot.services.python_sandbox.runtime import PythonSandbox

    sandbox = PythonSandbox()
    try:
        tool = next(item for item in skill_sandbox_tools() if item.name == "read_file")
        text = tool.invoke(
            {"file_path": "C:/Windows/win.ini"},
            {"configurable": {"python_sandbox": sandbox, "graph_request": CodexSkillRequest()}},
        )
    finally:
        sandbox.close()

    assert text == "只能访问本轮任务目录"


def test_skill_file_tool_reads_the_materialized_package():
    from apps.opspilot.metis.llm.agent.codex_skill import skill_sandbox_tools
    from apps.opspilot.services.python_sandbox.runtime import PythonSandbox

    sandbox = PythonSandbox()
    request = CodexSkillRequest(
        user_message="看磁盘",
        extra_config={"matched_skill_packages": [{"package_id": "disk-check", "skill_markdown": "先看挂载"}]},
    )
    try:
        tool = next(item for item in skill_sandbox_tools() if item.name == "read_file")
        text = tool.invoke(
            {"file_path": "/skills/disk-check/SKILL.md"},
            {"configurable": {"python_sandbox": sandbox, "graph_request": request}},
        )
    finally:
        sandbox.close()

    assert "先看挂载" in text


def test_forced_wiki_answer_publishes_no_tools(tmp_path):
    session = RecordingSession()
    graph = CodexSkillGraph(
        session,
        home_root=tmp_path,
        turn_timeout_seconds=300,
        tool_loader=_loader("knowledge_retrieve", "read_file"),
    )

    asyncio.run(graph.execute(CodexSkillRequest(user_message="这个告警是什么", max_model_calls=1)))

    assert session.turns[0][0].dynamic_tools == []


def test_clock_question_writes_current_time_into_instructions(tmp_path):
    session = RecordingSession()
    graph = CodexSkillGraph(session, home_root=tmp_path, turn_timeout_seconds=300)

    asyncio.run(graph.execute(CodexSkillRequest(user_message="现在几点")))

    assert "当前时间：" in session.turns[0][0].developer_instructions


def test_missing_attachment_call_replaces_the_claim(tmp_path):
    session = RecordingSession(outcome=CodexTurnOutcome(text="文件已经生成好了"))
    graph = CodexSkillGraph(
        session,
        home_root=tmp_path,
        turn_timeout_seconds=300,
        tool_loader=_loader("generate_attachment_file"),
    )

    response = asyncio.run(graph.execute(CodexSkillRequest(user_message="生成一份 txt 报告")))

    assert response.message == "智能体未能生成计划中的附件"


def test_generated_attachment_keeps_the_answer(tmp_path):
    from apps.opspilot.metis.llm.agent.codex_skill import _result_text

    text = _result_text({"filename": "report.txt", "file_url": "/files/report.txt", "when": object()})
    session = RecordingSession(
        outcome=CodexTurnOutcome(
            text="报告已经生成",
            tool_calls=[CodexToolCall(call_id="file-1", name="generate_attachment_file", arguments={}, result=text)],
        )
    )
    graph = CodexSkillGraph(
        session,
        home_root=tmp_path,
        turn_timeout_seconds=300,
        tool_loader=_loader("generate_attachment_file"),
    )

    response = asyncio.run(graph.execute(CodexSkillRequest(user_message="生成一份 txt 报告")))

    assert json.loads(text)["file_url"] == "/files/report.txt"
    assert response.message == "报告已经生成"


def test_stale_choice_does_not_start_codex(tmp_path):
    session = RecordingSession()
    graph = CodexSkillGraph(session, home_root=tmp_path, turn_timeout_seconds=300)

    response = asyncio.run(graph.execute(CodexSkillRequest(user_message="确认执行", extra_config={"stale_choice": True})))

    assert response.message == "这次选择无效。请刷新会话并回答最新的卡片。如果卡片已过期，请重新发起请求。"
    assert session.turns == []


def test_job_cancel_stays_in_code(tmp_path):
    session = RecordingSession()
    graph = CodexSkillGraph(session, home_root=tmp_path, turn_timeout_seconds=300)
    request = CodexSkillRequest(
        user_message="取消",
        extra_config={
            "choice_reply_text": "取消",
            "pending_question": {
                "job_confirmation": {"id": "card-1"},
                "options": [{"key": "yes", "label": "确认执行"}, {"key": "no", "label": "取消"}],
            },
        },
    )

    response = asyncio.run(graph.execute(request))

    assert response.message == "已取消本次脚本执行。"
    assert session.turns == []


def test_unrecognized_job_reply_enters_codex(tmp_path):
    session = RecordingSession()
    graph = CodexSkillGraph(session, home_root=tmp_path, turn_timeout_seconds=300)
    request = CodexSkillRequest(
        user_message="改成另一台机器",
        extra_config={
            "choice_reply_text": "改成另一台机器",
            "pending_question": {
                "job_confirmation": {"id": "card-1"},
                "options": [{"key": "yes", "label": "确认执行"}, {"key": "no", "label": "取消"}],
            },
        },
    )

    asyncio.run(graph.execute(request))

    assert session.turns


def test_job_confirm_runs_saved_script_then_starts_codex(tmp_path):
    session = RecordingSession()

    async def runner(_request, _tools):
        return "作业已提交"

    graph = CodexSkillGraph(session, home_root=tmp_path, turn_timeout_seconds=300, job_runner=runner)
    request = CodexSkillRequest(
        user_message="确认执行",
        extra_config={
            "choice_reply_text": "确认执行",
            "pending_question": {
                "job_confirmation": {"id": "card-1"},
                "options": [{"key": "yes", "label": "确认执行"}, {"key": "no", "label": "取消"}],
            },
        },
    )

    asyncio.run(graph.execute(request))

    assert "作业已提交" in session.turns[0][0].developer_instructions


def test_unattended_hides_choice_tool(tmp_path):
    session = RecordingSession()
    graph = CodexSkillGraph(
        session,
        home_root=tmp_path,
        turn_timeout_seconds=300,
        tool_loader=_loader("request_user_choice", "monitor_query_metric_data"),
    )

    asyncio.run(graph.execute(CodexSkillRequest(user_message="看一下磁盘", extra_config={"unattended": True})))

    names = [item["name"] for item in session.turns[0][0].dynamic_tools]
    assert names == ["monitor_query_metric_data"]
    assert "需要确认的工具已跳过" in session.turns[0][0].developer_instructions


def test_unattended_target_command_hides_choice_tool(tmp_path):
    session = RecordingSession()
    graph = CodexSkillGraph(
        session,
        home_root=tmp_path,
        turn_timeout_seconds=300,
        tool_loader=_loader("shell", "job_mgmt_list_targets", "request_user_choice", "execute"),
    )

    asyncio.run(
        graph.execute(
            CodexSkillRequest(
                user_message="在 192.0.2.41 上删除临时文件",
                extra_config={"unattended": True},
            )
        )
    )

    names = [item["name"] for item in session.turns[0][0].dynamic_tools]
    assert names == ["job_mgmt_list_targets"]
    assert "需要确认的工具已跳过" in session.turns[0][0].developer_instructions


def test_missing_skill_package_card_replaces_the_claim(tmp_path):
    session = RecordingSession(
        outcome=CodexTurnOutcome(
            text="技能包已经写入",
            tool_calls=[
                CodexToolCall(
                    call_id="pkg-1",
                    name="prepare_conversation_skill_package",
                    arguments={},
                    result="成稿还不完整，还缺：名称。补全后再整理。",
                )
            ],
        )
    )
    graph = CodexSkillGraph(
        session,
        home_root=tmp_path,
        turn_timeout_seconds=300,
        tool_loader=_loader("prepare_conversation_skill_package"),
    )

    response = asyncio.run(graph.execute(CodexSkillRequest(user_message="做成技能包")))

    assert response.message == "还没有发出技能包确认卡，技能包没有写入。"


def test_interrupt_before_the_turn_does_not_start_codex(tmp_path):
    session = RecordingSession()

    async def stopped(_execution_id):
        return True

    graph = CodexSkillGraph(session, home_root=tmp_path, turn_timeout_seconds=300, interrupt_checker=stopped)

    response = asyncio.run(graph.execute(CodexSkillRequest(user_message="看一下磁盘", extra_config={"execution_id": "exec-1"})))

    assert response.message == "执行已中断"
    assert session.turns == []


def test_interrupt_after_the_turn_discards_the_answer(tmp_path):
    session = RecordingSession(outcome=CodexTurnOutcome(text="磁盘正常", prompt_tokens=11, completion_tokens=4))
    calls = {"count": 0}

    async def stopped_after_start(_execution_id):
        calls["count"] += 1
        return calls["count"] > 1

    graph = CodexSkillGraph(session, home_root=tmp_path, turn_timeout_seconds=300, interrupt_checker=stopped_after_start)
    request = CodexSkillRequest(user_message="看一下磁盘", extra_config={"execution_id": "exec-1"})

    response = asyncio.run(graph.execute(request))

    stream_calls = {"count": 0}

    async def stop_stream(_execution_id):
        stream_calls["count"] += 1
        return stream_calls["count"] > 1

    stream_session = RecordingSession(outcome=CodexTurnOutcome(text="磁盘正常", prompt_tokens=11, completion_tokens=4))
    stream = CodexSkillGraph(stream_session, home_root=tmp_path, turn_timeout_seconds=300, interrupt_checker=stop_stream)
    events = _events(asyncio.run(_collect(stream.agui_stream(request))))
    error = next(event for event in events if event.get("type") == "RUN_ERROR")

    assert response.message == "执行已中断"
    assert response.llm_call_count == 1
    assert response.prompt_tokens == 11
    assert response.completion_tokens == 4
    assert session.turns
    assert not Path(session.turns[0][0].home_dir).exists()
    assert error["message"] == "执行已中断"
    assert error["code"] == "INTERRUPTED"
    assert stream_session.turns
    assert all("磁盘正常" not in json.dumps(event, ensure_ascii=False) for event in events)


def test_ppt_short_confirm_exports_once(tmp_path):
    session = RecordingSession(outcome=CodexTurnOutcome(text="我已经导出了"))
    seen = {}

    def settle(workspace):
        seen["path"] = workspace
        return "exported"

    graph = CodexSkillGraph(session, home_root=tmp_path, turn_timeout_seconds=300, ppt_settler=settle)
    request = CodexSkillRequest(
        user_message="确认生成",
        extra_config={"enabled_skill_packages": [{"package_id": "ppt-master", "name": "ppt-master"}]},
    )

    response = asyncio.run(graph.execute(request))

    assert response.message == "PPT 已导出，可以下载。"
    assert seen["path"].name in session.turns[0][0].developer_instructions
    assert "本轮空目录已由平台建好" in session.turns[0][0].developer_instructions
    assert seen["path"].is_dir() is False
    assert request.extra_config["matched_skill_packages"][0]["package_id"] == "ppt-master"


def test_ppt_export_before_pages_is_refused(tmp_path):
    execute = RecordingTool("execute")
    session = ScriptedSession([("execute", {"command": "python /skills/ppt-master/scripts/svg_to_pptx.py projects/demo --quick-generate"})])
    graph = CodexSkillGraph(
        session,
        home_root=tmp_path,
        turn_timeout_seconds=300,
        tool_loader=_loader_tools(execute),
        ppt_settler=lambda _workspace: "pages_missing",
    )
    request = CodexSkillRequest(
        user_message="确认生成",
        extra_config={"enabled_skill_packages": [{"package_id": "ppt-master", "name": "ppt-master"}]},
    )

    response = asyncio.run(graph.execute(request))

    assert execute.calls == []
    assert "svg_output 还没有页面" in session.outcome.tool_calls[0].result
    assert response.message == "页面 SVG 没有写出来，所以没有导出 pptx。"


def test_bare_continue_does_not_export_ppt(tmp_path):
    session = RecordingSession(outcome=CodexTurnOutcome(text="还在听"))
    graph = CodexSkillGraph(
        session,
        home_root=tmp_path,
        turn_timeout_seconds=300,
        ppt_settler=lambda _workspace: "exported",
    )
    request = CodexSkillRequest(
        user_message="继续",
        extra_config={"enabled_skill_packages": [{"package_id": "ppt-master", "name": "ppt-master"}]},
    )

    response = asyncio.run(graph.execute(request))

    assert response.message == "还在听"
    assert request.extra_config.get("matched_skill_packages", []) == []


def test_k8s_repair_reply_does_not_start_codex(tmp_path):
    session = RecordingSession()

    async def repair(analysis, group_by):
        return f"{analysis.get('cluster_name')}:{group_by}"

    graph = CodexSkillGraph(session, home_root=tmp_path, turn_timeout_seconds=300, repair_runner=repair)
    request = CodexSkillRequest(
        user_message="按目标",
        extra_config={
            "pending_question": {
                "kind": "k8s_repair_mode",
                "k8s_analysis": {"cluster_name": "prod", "issues_detail": [{"severity": "high"}]},
            }
        },
    )

    response = asyncio.run(graph.execute(request))

    assert response.message == "prod:target"
    assert session.turns == []


def test_k8s_repair_mismatch_starts_codex(tmp_path):
    session = RecordingSession()
    graph = CodexSkillGraph(session, home_root=tmp_path, turn_timeout_seconds=300)
    request = CodexSkillRequest(
        user_message="看看别的",
        extra_config={
            "pending_question": {
                "kind": "k8s_repair_mode",
                "k8s_analysis": {"cluster_name": "prod"},
            }
        },
    )

    asyncio.run(graph.execute(request))

    assert session.turns
    assert "pending_question" not in request.extra_config


def test_k8s_analysis_result_asks_for_a_repair_card(tmp_path):
    session = RecordingSession(
        outcome=CodexTurnOutcome(
            text="分析完了",
            tool_calls=[
                CodexToolCall(
                    call_id="call-1",
                    name="analyze_deployment_configurations",
                    arguments={},
                    result='{"issues_detail":[{"severity":"high","count":1}],"cluster_name":"prod"}',
                )
            ],
        )
    )
    graph = CodexSkillGraph(session, home_root=tmp_path, turn_timeout_seconds=300)

    response = asyncio.run(graph.execute(CodexSkillRequest(user_message="检查集群")))

    assert response.message == "请选择修复展示方式"


def test_k8s_analysis_saves_the_repair_card(tmp_path, monkeypatch):
    saved = {}

    def capture(conversation_key, payload):
        saved["conversation_key"] = conversation_key
        saved["payload"] = payload
        return payload

    monkeypatch.setattr("apps.opspilot.metis.llm.agent.codex_skill.save_pending_question", capture)
    session = RecordingSession(
        outcome=CodexTurnOutcome(
            text="分析完了",
            tool_calls=[
                CodexToolCall(
                    call_id="call-1",
                    name="analyze_deployment_configurations",
                    arguments={},
                    result='{"issues_detail":[{"severity":"high","count":1}],"cluster_name":"prod"}',
                )
            ],
        )
    )
    graph = CodexSkillGraph(session, home_root=tmp_path, turn_timeout_seconds=300)

    response = asyncio.run(graph.execute(CodexSkillRequest(user_message="检查集群", extra_config={"conversation_key": "skill:sess-9"})))

    assert response.message == "请选择修复展示方式"
    assert saved["conversation_key"] == "skill:sess-9"
    assert saved["payload"]["kind"] == "k8s_repair_mode"
    assert saved["payload"]["question"] == "请选择修复展示方式"


def test_unattended_k8s_analysis_shows_the_full_report(tmp_path):
    session = RecordingSession(
        outcome=CodexTurnOutcome(
            text="分析完了",
            tool_calls=[
                CodexToolCall(
                    call_id="call-1",
                    name="analyze_deployment_configurations",
                    arguments={},
                    result='{"issues_detail":[{"severity":"high","count":1}],"cluster_name":"prod"}',
                )
            ],
        )
    )

    async def repair(analysis, group_by):
        return f"{analysis.get('cluster_name')}:{group_by}"

    graph = CodexSkillGraph(session, home_root=tmp_path, turn_timeout_seconds=300, repair_runner=repair)

    response = asyncio.run(graph.execute(CodexSkillRequest(user_message="检查集群", extra_config={"unattended": True})))

    assert response.message == "prod:all"


class RecordingTool:
    def __init__(self, name, metadata=None):
        self.name = name
        self.description = name
        self.metadata = metadata or {}
        self.calls = []

    def invoke(self, arguments, config=None):
        self.calls.append((arguments, config))
        return "ran"


class ScriptedSession(RecordingSession):
    def __init__(self, script, plan_text=""):
        super().__init__()
        self.script = script
        self.plan_text = plan_text

    async def __call__(self, turn, executors):
        if self.plan_text:
            turn.tool_gate.note_plan(self.plan_text)
        calls = []
        for name, arguments in self.script:
            text = executors[name](arguments)
            calls.append(CodexToolCall(call_id=name, name=name, arguments=arguments, result=text))
        self.outcome = CodexTurnOutcome(text="好的", tool_calls=calls)
        return await super().__call__(turn, executors)


def _report_extra():
    return {"caller_identity": {"username": "ada", "domain": "local", "team_id": 1}, "skill_session_id": "sess-1"}


def test_shell_after_a_job_tool_is_refused(tmp_path):
    shell = RecordingTool("shell_execute")
    listed = RecordingTool("job_mgmt_list_targets")
    session = ScriptedSession([("job_mgmt_list_targets", {}), ("shell_execute", {"commands": ["rm /tmp/a"]})])
    graph = CodexSkillGraph(
        session,
        home_root=tmp_path,
        turn_timeout_seconds=300,
        tool_loader=_loader_tools(listed, shell),
    )

    asyncio.run(graph.execute(CodexSkillRequest(user_message="看一下磁盘")))

    assert listed.calls
    assert shell.calls == []
    assert session.outcome.tool_calls[1].result == LOCAL_EXECUTION_REFUSAL


def test_organization_choice_leaves_the_turn(tmp_path):
    from apps.opspilot.services.skill_channel_tool_organization import OrganizationChoiceRequired

    class Chooser:
        name = "cmdb_search"
        description = "查配置"

        def invoke(self, _arguments, config=None):
            raise OrganizationChoiceRequired("请选择组织，回复序号或完整路径。")

    class Session:
        async def __call__(self, _turn, executors):
            _tool_call_response({"tool": "cmdb_search", "arguments": {"keyword": "nginx"}}, executors)
            return CodexTurnOutcome(text="不应该出现")

    graph = CodexSkillGraph(
        Session(),
        home_root=tmp_path,
        turn_timeout_seconds=300,
        tool_loader=_loader_tools(Chooser()),
    )
    with pytest.raises(OrganizationChoiceRequired) as raised:
        asyncio.run(graph.execute(CodexSkillRequest(user_message="查一下 nginx")))

    assert raised.value.reply == "请选择组织，回复序号或完整路径。"
    assert list(tmp_path.iterdir()) == []


def test_mysql_catalog_stays_published_when_it_exceeds_the_dynamic_pool_threshold(monkeypatch):
    from apps.opspilot.metis.llm.agent.codex_skill import _load_published_tools
    from apps.opspilot.metis.llm.chain.entity import ToolsServer
    from apps.opspilot.metis.llm.chain.node import ToolsNodes

    monkeypatch.setattr(ToolsNodes, "get_llm_client", lambda self, request, **kwargs: None)
    request = CodexSkillRequest(
        tools_servers=[ToolsServer(name="mysql", url="langchain:mysql")],
        openai_api_base="http://127.0.0.1:9",
        openai_api_key="x",
        model="qwen",
    )

    tools = asyncio.run(_load_published_tools(request))

    names = {tool.name for tool in tools}
    assert len(tools) > request.tool_pool_config.auto_activate_threshold
    assert "list_mysql_tables" in names


def test_answer_text_reaches_the_client_while_the_turn_is_still_running(tmp_path):
    seen = asyncio.Event()

    class Session:
        async def __call__(self, turn, _executors):
            turn.live_text.put_nowait("磁盘")
            await asyncio.wait_for(seen.wait(), timeout=1)
            turn.live_text.put_nowait("正常")
            return CodexTurnOutcome(text="磁盘正常")

    graph = CodexSkillGraph(Session(), home_root=tmp_path, turn_timeout_seconds=300)

    async def collect():
        frames = []
        async for line in graph.agui_stream(CodexSkillRequest(user_message="看一下磁盘")):
            frames.append(line)
            if any(event.get("delta") == "磁盘" for event in _events(frames)):
                seen.set()
        return frames

    frames = asyncio.run(collect())
    contents = [event["delta"] for event in _events(frames) if event.get("type") == "TEXT_MESSAGE_CONTENT"]
    assert contents == ["磁盘", "正常"]
    assert _events(frames)[0]["type"] == "RUN_STARTED"
    assert _events(frames)[-1]["type"] == "RUN_FINISHED"


def test_plan_and_tool_reach_the_client_before_the_answer(tmp_path):
    tool = RecordingTool("alerts_list_alerts")

    class Session(RecordingSession):
        async def __call__(self, turn, executors):
            turn.live_text.put_nowait(LivePlanUpdate(("汇总告警", "生成报告")))
            result = executors["alerts_list_alerts"]({"status": "active"})
            turn.live_text.put_nowait("报告已经生成")
            self.outcome = CodexTurnOutcome(
                text="报告已经生成",
                plan_steps=[CodexPlanStep(0, "汇总告警"), CodexPlanStep(1, "生成报告")],
                tool_calls=[CodexToolCall("alerts_list_alerts", "alerts_list_alerts", {"status": "active"}, result)],
            )
            return await super().__call__(turn, executors)

    graph = CodexSkillGraph(
        Session(),
        home_root=tmp_path,
        turn_timeout_seconds=300,
        tool_loader=_loader_tools(tool),
    )
    events = _events(asyncio.run(_collect(graph.agui_stream(CodexSkillRequest(user_message="汇总活动告警，生成 PPT")))))
    plan_at = next(index for index, event in enumerate(events) if event.get("name") == "planned_execution_step")
    tool_at = next(index for index, event in enumerate(events) if event.get("type") == "TOOL_CALL_START")
    text_at = next(index for index, event in enumerate(events) if event.get("type") == "TEXT_MESSAGE_CONTENT")

    assert plan_at < tool_at < text_at
    assert sum(event.get("type") == "TOOL_CALL_START" for event in events) == 1
    assert events[text_at]["delta"] == "报告已经生成"
    assert tool.calls


def test_live_answer_drops_think_markers_as_deltas_arrive():
    from apps.opspilot.metis.llm.agent.codex_skill import LiveAnswer

    queue = asyncio.Queue()
    live = LiveAnswer(queue)
    live.push("<thi")
    live.push("nk>内部</think>磁")
    live.push("盘")
    live.flush()

    visible = []
    while not queue.empty():
        visible.append(queue.get_nowait())
    assert "".join(visible) == "磁盘"


def test_stream_keepalive_arrives_before_the_answer(tmp_path, monkeypatch):
    monkeypatch.setattr("apps.opspilot.metis.llm.chain.graph.SSE_KEEPALIVE_INTERVAL_SECONDS", 0.01)
    release = asyncio.Event()

    class Session:
        async def __call__(self, _turn, _executors):
            await release.wait()
            return CodexTurnOutcome(text="磁盘正常")

    graph = CodexSkillGraph(Session(), home_root=tmp_path, turn_timeout_seconds=300)

    async def collect():
        frames = []
        async for line in graph.agui_stream(CodexSkillRequest(user_message="看一下磁盘")):
            frames.append(line)
            if ": keepalive" in line:
                release.set()
        return frames

    frames = asyncio.run(collect())
    keepalive_at = next(index for index, line in enumerate(frames) if ": keepalive" in line)
    answer_at = next(index for index, line in enumerate(frames) if "磁盘正常" in line)
    assert keepalive_at < answer_at
    assert list(tmp_path.iterdir()) == []


def test_closing_the_stream_stops_the_turn(tmp_path):
    entered = asyncio.Event()

    class Session:
        async def __call__(self, _turn, _executors):
            entered.set()
            await asyncio.Event().wait()
            return CodexTurnOutcome(text="不应该出现")

    graph = CodexSkillGraph(Session(), home_root=tmp_path, turn_timeout_seconds=300)

    async def main():
        agen = graph.agui_stream(CodexSkillRequest(user_message="看一下磁盘"))
        reader = asyncio.create_task(agen.__anext__())
        await entered.wait()
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)

    asyncio.run(main())
    assert list(tmp_path.iterdir()) == []


def test_shell_runs_before_any_target_signal(tmp_path):
    shell = RecordingTool("shell_execute")
    session = ScriptedSession([("shell_execute", {"commands": ["echo ok"]})])
    graph = CodexSkillGraph(
        session,
        home_root=tmp_path,
        turn_timeout_seconds=300,
        tool_loader=_loader_tools(shell),
    )

    asyncio.run(graph.execute(CodexSkillRequest(user_message="看一下磁盘")))

    sandbox = shell.calls[0][1]["configurable"]["python_sandbox"]
    assert session.outcome.tool_calls[0].result == "ran"
    assert sandbox._closed is True


def test_tool_config_keeps_the_request_context(tmp_path):
    shell = RecordingTool("shell_execute")
    session = ScriptedSession([("shell_execute", {"commands": ["echo ok"]}), ("shell_execute", {"commands": ["echo again"]})])
    graph = CodexSkillGraph(
        session,
        home_root=tmp_path,
        turn_timeout_seconds=300,
        tool_loader=_loader_tools(shell),
    )
    request = CodexSkillRequest(
        user_message="看一下磁盘",
        user_id="ada",
        thread_id="thread-1",
        locale="zh-Hans",
        chat_history=[
            ChatHistory(event="bot", message="已生成 Word 报告：巡检.docx。例如 样例.xlsx"),
            ChatHistory(event="user", message="再改一版"),
        ],
        extra_config={"node_id": "node-9", "flow_id": "flow-3", "entry_type": "workflow", "execution_id": "exec-1"},
    )

    asyncio.run(graph.execute(request))

    first, second = (call[1]["configurable"] for call in shell.calls)
    assert first["node_id"] == "node-9"
    assert first["flow_id"] == "flow-3"
    assert first["entry_type"] == "workflow"
    assert first["user_id"] == "ada"
    assert first["locale"] == "zh-Hans"
    assert first["execution_id"] == "exec-1"
    assert first["thread_id"] == "thread-1"
    assert first["attachment_versioning"] is True
    assert first["prior_attachment_filenames"] == ["巡检.docx"]
    assert first["attachment_run_token"]
    assert second["attachment_run_token"] == first["attachment_run_token"]
    assert first["python_sandbox"] is second["python_sandbox"]


def test_plan_marked_as_target_refuses_later_shell(tmp_path):
    shell = RecordingTool("shell_execute")
    session = ScriptedSession(
        [("shell_execute", {"commands": ["rm /tmp/a"]})],
        plan_text="在 192.0.2.41 上删除临时文件",
    )
    graph = CodexSkillGraph(
        session,
        home_root=tmp_path,
        turn_timeout_seconds=300,
        tool_loader=_loader_tools(shell),
    )

    asyncio.run(graph.execute(CodexSkillRequest(user_message="看一下磁盘")))

    assert shell.calls == []
    assert session.outcome.tool_calls[0].result == LOCAL_EXECUTION_REFUSAL


def test_action_waits_for_a_lookup_result(tmp_path):
    action = RecordingTool(
        "job_mgmt_run_custom",
        {"lookup_before_action": True, "consumes_resource": "job_mgmt.target", "readOnlyHint": False},
    )
    session = ScriptedSession([("job_mgmt_run_custom", {"name": "清理"})])
    graph = CodexSkillGraph(
        session,
        home_root=tmp_path,
        turn_timeout_seconds=300,
        tool_loader=_loader_tools(action),
    )

    asyncio.run(graph.execute(CodexSkillRequest(user_message="看一下磁盘")))

    assert action.calls == []
    assert session.outcome.tool_calls[0].result == LOOKUP_REQUIRED_MESSAGE


def test_lookup_result_lets_the_action_run(tmp_path):
    lookup = RecordingTool(
        "job_mgmt_list_targets",
        {"readOnlyHint": True, "produces_resource": "job_mgmt.target"},
    )
    action = RecordingTool(
        "job_mgmt_run_custom",
        {"lookup_before_action": True, "consumes_resource": "job_mgmt.target", "readOnlyHint": False},
    )
    session = ScriptedSession([("job_mgmt_list_targets", {}), ("job_mgmt_run_custom", {"name": "清理"})])
    graph = CodexSkillGraph(
        session,
        home_root=tmp_path,
        turn_timeout_seconds=300,
        tool_loader=_loader_tools(lookup, action),
    )

    asyncio.run(graph.execute(CodexSkillRequest(user_message="看一下磁盘")))

    assert action.calls
    assert session.outcome.tool_calls[1].result == "ran"


def test_saved_job_report_continuation_skips_codex(tmp_path):
    session = RecordingSession()

    async def loader(_scope):
        return type("Report", (), {"task_id": 9, "draft": object()})()

    async def finisher(_request, report, _tools):
        return f"已根据作业 #{report.task_id}交付 TXT 报告。"

    graph = CodexSkillGraph(
        session,
        home_root=tmp_path,
        turn_timeout_seconds=300,
        report_loader=loader,
        report_finisher=finisher,
    )

    response = asyncio.run(graph.execute(CodexSkillRequest(user_message="继续", extra_config=_report_extra())))

    assert response.message == "已根据作业 #9交付 TXT 报告。"
    assert session.turns == []


def test_other_sentence_clears_the_unfinished_report(tmp_path):
    session = RecordingSession()
    cleared = []

    async def clearer(scope):
        cleared.append(scope)

    graph = CodexSkillGraph(session, home_root=tmp_path, turn_timeout_seconds=300, report_clearer=clearer)

    asyncio.run(graph.execute(CodexSkillRequest(user_message="看一下磁盘", extra_config=_report_extra())))

    assert cleared
    assert session.turns


def test_business_tool_replaces_same_named_mcp_tool(tmp_path, caplog):
    mcp = RecordingTool("disk")
    mcp.metadata = {"opspilot_mcp": True}
    business = RecordingTool("disk")
    session = ScriptedSession([("disk", {})])
    graph = CodexSkillGraph(session, home_root=tmp_path, turn_timeout_seconds=300, tool_loader=_loader_tools(mcp, business))

    with caplog.at_level("WARNING", logger="opspilot"):
        asyncio.run(graph.execute(CodexSkillRequest(user_message="看一下磁盘")))

    assert business.calls
    assert mcp.calls == []
    assert len(session.turns[0][0].dynamic_tools) == 1
    assert "event=codex_tool_name_dropped" in caplog.text
    assert "name=disk" in caplog.text


def test_later_mcp_tool_does_not_replace_business_tool(tmp_path):
    business = RecordingTool("disk")
    mcp = RecordingTool("disk")
    mcp.metadata = {"opspilot_mcp": True}
    session = ScriptedSession([("disk", {})])
    graph = CodexSkillGraph(session, home_root=tmp_path, turn_timeout_seconds=300, tool_loader=_loader_tools(business, mcp))

    asyncio.run(graph.execute(CodexSkillRequest(user_message="看一下磁盘")))

    assert business.calls
    assert mcp.calls == []


def test_loaded_mcp_tools_are_marked_and_business_tools_are_not():
    from apps.opspilot.metis.llm.agent.codex_skill import _mark_loaded_mcp_tools

    business = RecordingTool("disk")
    mcp = RecordingTool("disk")
    remote = RecordingTool("remote")
    node = type("Node", (), {"_category_tool_map": {"job_mgmt": [business]}})()
    request = type(
        "Request",
        (),
        {"tools_servers": [type("Server", (), {"url": "https://mcp.example/sse"})(), type("Server", (), {"url": "langchain:job_mgmt"})()]},
    )()

    marked = _mark_loaded_mcp_tools(request, node, [mcp, business, remote])

    assert marked[0].metadata["opspilot_mcp"] is True
    assert "opspilot_mcp" not in marked[1].metadata
    assert marked[2].metadata["opspilot_mcp"] is True


def test_interrupt_during_the_turn_cancels_the_wait(tmp_path):
    del tmp_path
    started = asyncio.Event()

    async def hang():
        started.set()
        await asyncio.sleep(30)
        return "still running"

    async def checker(_execution_id):
        await started.wait()
        return True

    turn = PreparedCodexTurn(
        model="",
        api_base="",
        api_key="",
        developer_instructions="",
        user_text="",
        images=[],
        dynamic_tools=[],
        home_dir="",
        cwd="",
        thread_config={},
        execution_id="exec-1",
        interrupt_checker=checker,
    )

    with pytest.raises(CodexTurnInterrupted):
        asyncio.run(_run_codex_until_interrupt(hang(), turn, interval=0.01))


def test_plan_delta_marks_the_turn_before_the_next_tool():
    from apps.opspilot.metis.llm.agent.codex_skill import TurnToolGate, _bind_plan_observer

    gate = TurnToolGate([RecordingTool("shell_execute")], target_marked=False)
    routed = []

    class Router:
        def route_notification(self, notification):
            routed.append(notification.method)

    class Client:
        _router = Router()

    restore = _bind_plan_observer(Client(), gate)
    first = type("Note", (), {"method": "item/plan/delta", "payload": {"itemId": "p1", "delta": "在 "}})()
    second = type("Note", (), {"method": "item/plan/delta", "payload": {"itemId": "p1", "delta": "192.0.2.41 上删除临时文件"}})()
    Client._router.route_notification(first)
    assert gate.refusal("shell_execute") is None
    Client._router.route_notification(second)

    assert gate.refusal("shell_execute") == LOCAL_EXECUTION_REFUSAL
    assert routed == ["item/plan/delta", "item/plan/delta"]
    restore()
    gate.target_marked = False
    Client._router.route_notification(second)
    assert gate.target_marked is False


def test_completed_plan_item_marks_the_turn():
    from apps.opspilot.metis.llm.agent.codex_skill import TurnToolGate, _bind_plan_observer

    gate = TurnToolGate([RecordingTool("execute")], target_marked=False)

    class Router:
        def route_notification(self, notification):
            return None

    class Client:
        _router = Router()

    restore = _bind_plan_observer(Client(), gate)
    note = type(
        "Note",
        (),
        {"method": "item/completed", "payload": {"item": {"type": "plan", "text": "在 192.0.2.41 上删除临时文件"}}},
    )()
    Client._router.route_notification(note)
    restore()

    assert gate.refusal("execute") == LOCAL_EXECUTION_REFUSAL


def test_turn_plan_update_replaces_steps_and_marks_the_target():
    from apps.opspilot.metis.llm.agent.codex_skill import TurnToolGate, _apply_observed_plan, _bind_plan_observer

    gate = TurnToolGate([RecordingTool("shell_execute")], target_marked=False)
    sink: list[str] = []

    class Router:
        def route_notification(self, notification):
            return None

    class Client:
        _router = Router()

    seen: list[list[str]] = []
    restore = _bind_plan_observer(Client(), gate, sink, seen.append)
    first = type("Note", (), {"method": "turn/plan/updated", "payload": {"plan": [{"step": "先看一眼"}]}})()
    second = type(
        "Note",
        (),
        {
            "method": "turn/plan/updated",
            "payload": SimpleNamespace(
                plan=[
                    SimpleNamespace(step="查看磁盘"),
                    SimpleNamespace(step="在 192.0.2.41 上删除临时文件"),
                ]
            ),
        },
    )()
    Client._router.route_notification(first)
    Client._router.route_notification(second)
    restore()

    assert sink == ["查看磁盘", "在 192.0.2.41 上删除临时文件"]
    assert seen[-1] == sink
    assert gate.refusal("shell_execute") == LOCAL_EXECUTION_REFUSAL
    shown = _apply_observed_plan(CodexTurnOutcome(text="好"), sink)
    assert [step.title for step in shown.plan_steps] == sink
    kept = _apply_observed_plan(CodexTurnOutcome(plan_steps=[CodexPlanStep(step_index=0, title="结果里的步骤")]), sink)
    assert [step.title for step in kept.plan_steps] == ["结果里的步骤"]


def _capture_pending(monkeypatch):
    saved = {}

    def capture(key, payload):
        saved["key"] = key
        saved["payload"] = payload
        return {"choice_id": "choice-1", "kind": payload.get("kind"), "job_confirmation": payload.get("job_confirmation") or {}}

    monkeypatch.setattr("apps.opspilot.metis.llm.middleware.terminal_user_choice.save_pending_question", capture)
    return saved


def test_turn_timeout_stops_and_uses_the_existing_sentence(tmp_path):
    async def hang(_turn, _executors):
        await asyncio.sleep(30)
        return CodexTurnOutcome(text="还在跑")

    graph = CodexSkillGraph(hang, home_root=tmp_path, turn_timeout_seconds=1)

    response = asyncio.run(graph.execute(CodexSkillRequest(user_message="看一下", locale="zh-Hans")))

    assert response.message == "智能体执行超时（>1s），请稍后重试"
    assert list(tmp_path.iterdir()) == []


def test_user_choice_saves_the_card_and_exits(tmp_path, monkeypatch):
    saved = _capture_pending(monkeypatch)
    choice = RecordingTool("request_user_choice")
    shell = RecordingTool("shell_execute")
    session = ScriptedSession(
        [
            ("request_user_choice", {"question": "继续吗？", "question_type": "confirm"}),
            ("shell_execute", {"commands": ["echo hi"]}),
        ]
    )
    graph = CodexSkillGraph(session, home_root=tmp_path, turn_timeout_seconds=300, tool_loader=_loader_tools(choice, shell))

    lines = asyncio.run(
        _collect(
            graph.agui_stream(
                CodexSkillRequest(
                    user_message="帮我看一下",
                    thread_id="choice-1",
                    extra_config={"conversation_key": "thread:choice-1"},
                )
            )
        )
    )
    events = _events(lines)
    text = next(event["delta"] for event in events if event.get("type") == "TEXT_MESSAGE_CONTENT")
    card = next(event for event in events if event.get("name") == "user_choice_request")

    assert text.startswith("继续吗？")
    assert "1. 是" in text
    assert card["value"]["title"] == "继续吗？"
    assert card["value"]["choice_id"] == saved["payload"]["choice_id"]
    assert events[-1]["type"] == "RUN_FINISHED"
    assert shell.calls == []
    assert choice.calls == []
    assert saved["key"] == "thread:choice-1"
    assert saved["payload"]["kind"] == "user_choice"
    assert list(tmp_path.iterdir()) == []


def test_invalid_user_choice_stays_in_the_turn(tmp_path):
    choice = RecordingTool("request_user_choice")
    shell = RecordingTool("shell_execute")
    session = ScriptedSession(
        [
            ("request_user_choice", {"question": "  ", "question_type": "confirm"}),
            ("shell_execute", {"commands": ["echo hi"]}),
        ]
    )
    graph = CodexSkillGraph(session, home_root=tmp_path, turn_timeout_seconds=300, tool_loader=_loader_tools(choice, shell))

    asyncio.run(graph.execute(CodexSkillRequest(user_message="帮我看一下", extra_config={"conversation_key": "thread:bad"})))

    assert session.outcome.tool_calls[0].result == "请提供完整的问句。"
    assert shell.calls


def test_job_tool_confirmation_exits_before_the_next_tool(tmp_path, monkeypatch):
    from apps.opspilot.metis.llm.common.chat_message import ToolMessage

    saved = _capture_pending(monkeypatch)

    class JobTool:
        name = "job_mgmt_run_custom"
        description = "run"
        metadata = {}

        def invoke(self, arguments, config=None):
            del arguments, config
            return ToolMessage(
                content="等待确认",
                name="job_mgmt_run_custom",
                tool_call_id="call-job",
                artifact={
                    "job_confirmation": {
                        "id": "job-1",
                        "question": "确认执行这段脚本吗？",
                        "options": ["确认执行", "取消"],
                    }
                },
            )

    shell = RecordingTool("shell_execute")
    session = ScriptedSession(
        [
            ("job_mgmt_run_custom", {"script": "echo hi"}),
            ("shell_execute", {"commands": ["echo later"]}),
        ]
    )
    graph = CodexSkillGraph(
        session,
        home_root=tmp_path,
        turn_timeout_seconds=300,
        tool_loader=_loader_tools(JobTool(), shell),
    )

    request = CodexSkillRequest(
        user_message="跑一下",
        extra_config={
            "conversation_key": "thread:job-1",
            "caller_identity": {"username": "ada", "domain": "local", "team_id": 1},
        },
    )
    lines = asyncio.run(_collect(graph.agui_stream(request)))
    events = _events(lines)
    text = next(event["delta"] for event in events if event.get("type") == "TEXT_MESSAGE_CONTENT")
    card = next(event for event in events if event.get("name") == "user_choice_request")

    assert "确认执行这段脚本吗？" in text
    assert card["value"]["purpose"] == "job_confirmation"
    assert card["value"]["choice_id"] == saved["payload"]["choice_id"]
    assert shell.calls == []
    assert saved["payload"]["job_confirmation"]["id"] == "job-1"
    assert list(tmp_path.iterdir()) == []


def test_saved_card_runs_before_the_next_codex_turn(tmp_path):
    from apps.opspilot.metis.llm.common.chat_message import AIMessage, ToolMessage
    from apps.opspilot.metis.llm.common.tool_input import register_input_replay, user_input_artifact
    from apps.opspilot.utils.pending_question import serialize_evidence

    class Review:
        name = "handle_review"
        description = "review"
        metadata = {}

        def __init__(self):
            self.calls = []

        def invoke(self, arguments, config=None):
            option = (config or {}).get("configurable", {}).get("choice_option")
            self.calls.append((arguments, option))
            return "已处理"

    tool = Review()
    register_input_replay(tool, lambda request: request["options"] == ["采用", "放弃"])
    evidence = [
        AIMessage(content="", tool_calls=[{"id": "original", "name": "handle_review", "args": {"record": "chosen"}}]),
        ToolMessage(
            content="待定",
            tool_call_id="original",
            name="handle_review",
            artifact=user_input_artifact("采用此记录？", ["采用", "放弃"]),
        ),
    ]
    session = RecordingSession()
    graph = CodexSkillGraph(session, home_root=tmp_path, turn_timeout_seconds=300, tool_loader=_loader_tools(tool))

    asyncio.run(
        graph.execute(
            CodexSkillRequest(
                user_message="采用",
                extra_config={
                    "selected_choice": True,
                    "choice_option": "采用",
                    "pending_question": {
                        "kind": "user_choice",
                        "question": "采用此记录？",
                        "options": [{"key": "采用", "label": "采用"}, {"key": "放弃", "label": "放弃"}],
                        "tool_input_call_id": "original",
                        "evidence_messages": serialize_evidence(evidence),
                    },
                },
            )
        )
    )

    assert tool.calls == [({"record": "chosen"}, "采用")]
    turn, _executors = session.turns[0]
    assert "已按确认卡执行。结果：已处理" in turn.developer_instructions


def test_unrestorable_card_does_not_start_codex(tmp_path):
    session = RecordingSession()
    graph = CodexSkillGraph(session, home_root=tmp_path, turn_timeout_seconds=300, tool_loader=_loader("handle_review"))

    response = asyncio.run(
        graph.execute(
            CodexSkillRequest(
                user_message="采用",
                extra_config={
                    "selected_choice": True,
                    "choice_option": "采用",
                    "pending_question": {
                        "kind": "user_choice",
                        "question": "采用此记录？",
                        "options": [{"key": "采用", "label": "采用"}],
                        "tool_input_call_id": "forged",
                        "evidence_messages": [],
                    },
                },
            )
        )
    )

    assert session.turns == []
    assert response.message == "无法恢复这张卡片的原始工具调用，请重新发起请求。"


def test_selected_job_target_is_kept_for_the_next_turn(tmp_path):
    disk = RecordingTool("disk")
    session = ScriptedSession([("disk", {})])
    graph = CodexSkillGraph(session, home_root=tmp_path, turn_timeout_seconds=300, tool_loader=_loader_tools(disk))
    target = {"name": "web-1", "ip": "192.0.2.10", "source": "node_mgmt", "id": "h1"}

    asyncio.run(
        graph.execute(
            CodexSkillRequest(
                user_message="继续看磁盘",
                extra_config={
                    "selected_choice": True,
                    "pending_question": {
                        "kind": "user_choice",
                        "job_target_choice": {"owner": {"username": "ada", "domain": "local", "team_id": 1}},
                        "selected_job_target": target,
                    },
                },
            )
        )
    )

    turn, _executors = session.turns[0]
    assert "本次作业已选目标为 web-1 192.0.2.10 (node_mgmt:h1)。" in turn.developer_instructions
    assert disk.calls[0][1]["configurable"]["_selected_job_target"] == target


def test_debug_trace_names_the_chain_and_omits_secrets(tmp_path, caplog):
    sentinel = "sk-SENTINEL-9f3c"
    disk = RecordingTool("disk")

    def invoke(arguments, config=None):
        disk.calls.append((arguments, config))
        return f"result {sentinel}"

    disk.invoke = invoke
    session = ScriptedSession([("disk", {"path": sentinel})])
    graph = CodexSkillGraph(session, home_root=tmp_path, turn_timeout_seconds=300, tool_loader=_loader_tools(disk))

    with caplog.at_level("DEBUG", logger="opspilot"):
        response = asyncio.run(
            graph.execute(
                CodexSkillRequest(
                    user_message=f"请看 {sentinel}",
                    model="gpt-test",
                    openai_api_key=sentinel,
                    extra_config={"execution_id": "exec-trace-1"},
                )
            )
        )

    records = [record for record in caplog.records if record.name == "opspilot" and str(record.msg).startswith("event=codex_")]
    by_event = {str(record.msg).split(" ", 1)[0]: record for record in records}
    start = by_event["event=codex_turn_start"]
    done = by_event["event=codex_tool_done"]
    output = by_event["event=codex_turn_output"]
    result = by_event["event=codex_turn_result"]

    assert response.message == "好的"
    assert disk.calls[0][0] == {"path": sentinel}
    assert start.msg == "event=codex_turn_start execution_id=%s model=%s tool_count=%s tools=%s image_count=%s"
    assert start.args == ("exec-trace-1", "gpt-test", 1, "disk", 0)
    assert start.getMessage() == "event=codex_turn_start execution_id=exec-trace-1 model=gpt-test tool_count=1 tools=disk image_count=0"
    assert by_event["event=codex_tool_start"].args == ("disk",)
    assert done.msg == "event=codex_tool_done name=%s result_chars=%s outcome=%s"
    assert done.args == ("disk", len(f"result {sentinel}"), "ran")
    assert output.args == ("exec-trace-1", len("好的"), 0, 1, 0, 0)
    assert result.args == ("exec-trace-1", len("好的"), "none")
    assert all(record.exc_info is None for record in records)
    rendered = "\n".join(record.getMessage() for record in caplog.records)
    assert sentinel not in rendered
    assert sentinel not in caplog.text


def test_codex_status_wrapper_shows_the_provider_message():
    url = "http://127.0.0.1:8785/v1/responses"
    shown = user_facing_provider_error(RuntimeError(f"unexpected status 401 Unauthorized: invalid api key, url: {url}"))
    assert shown == "invalid api key"
    assert url not in shown
    longer = user_facing_provider_error(RuntimeError(f"unexpected status 400 Bad Request: Invalid request: model missing, url: {url}"))
    assert longer == "Invalid request: model missing"
    bare = user_facing_provider_error(RuntimeError(f"unexpected status 502 Bad Gateway, url: {url}"))
    assert bare == "unexpected status 502 Bad Gateway"
    assert url not in bare


def test_thread_start_payload_uses_pinned_codex_types():
    # openai-codex 只在 opspilot extra 里。顶层导入会让没装这个 extra 的整份测试收集失败。
    codex_root = importlib.import_module("openai_codex")
    assert not hasattr(codex_root, "ReasoningEffort")

    from openai_codex import ApprovalMode, ImageInput, Sandbox, TextInput
    from openai_codex._approval_mode import _approval_mode_override_settings
    from openai_codex._inputs import _to_wire_turn_input
    from openai_codex._sandbox import _sandbox_policy
    from openai_codex.generated.v2_all import TurnStartParams
    from openai_codex.types import ReasoningEffort, ReasoningSummary

    secret = "probe-key"
    assert ReasoningEffort.medium.value == "medium"
    assert ReasoningSummary(root="none").root == "none"
    turn = PreparedCodexTurn(
        model="gpt-4o",
        api_base="http://127.0.0.1/v1",
        api_key=secret,
        developer_instructions="规则",
        user_text="看磁盘",
        images=[],
        dynamic_tools=[{"type": "function", "name": "read_file", "description": "读", "inputSchema": {"type": "object"}}],
        home_dir="D:/tmp/h",
        cwd="D:/tmp/h",
        thread_config={"model": "gpt-4o", "model_reasoning_summary": "none"},
    )

    payload = _thread_start_payload(turn)

    assert payload["approvalPolicy"] == "never"
    assert payload["sandbox"] == "read-only"
    assert payload["modelProvider"] == "opspilot"
    assert payload["ephemeral"] is True
    assert payload["developerInstructions"] == "规则"
    assert payload["dynamicTools"] == turn.dynamic_tools
    assert "model_reasoning_effort" not in payload["config"]
    assert secret not in json.dumps(payload)

    wire, tool_output = _to_wire_turn_input([TextInput("看磁盘"), ImageInput("data:image/png;base64,abc")])
    approval, reviewer = _approval_mode_override_settings(ApprovalMode.deny_all)
    first = TurnStartParams(
        thread_id="thread-1",
        input=wire,
        tool_output=tool_output,
        approval_policy=approval,
        approvals_reviewer=reviewer,
        effort=ReasoningEffort.medium,
        sandbox_policy=_sandbox_policy(Sandbox.read_only),
        summary=ReasoningSummary(root="none"),
    )
    dumped = first.model_dump(by_alias=True, exclude_none=True, mode="json")
    assert dumped["approvalPolicy"] == "never"
    assert dumped["effort"] == "medium"
    assert dumped["summary"] == "none"
    assert dumped["sandboxPolicy"] == {"networkAccess": False, "type": "readOnly"}
    assert dumped["input"][0]["text"] == "看磁盘"
    assert dumped["input"][1] == {"type": "image", "url": "data:image/png;base64,abc"}
    assert "temperature" not in dumped
    retry = TurnStartParams(
        thread_id="thread-1",
        input=wire,
        tool_output=tool_output,
        approval_policy=approval,
        approvals_reviewer=reviewer,
        sandbox_policy=_sandbox_policy(Sandbox.read_only),
        summary=ReasoningSummary(root="none"),
    )
    retry_dump = retry.model_dump(by_alias=True, exclude_none=True, mode="json")
    assert "effort" not in retry_dump
    assert retry_dump["summary"] == "none"
    assert secret not in json.dumps(dumped)
