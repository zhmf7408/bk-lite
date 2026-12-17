"""DeepAgent 阶段耗时日志：区分规划模型慢还是规划拆步不合理。"""

import logging

import pytest

from apps.opspilot.metis.llm.agent.stage_timing import STAGE_TIMING_LOG, bound_thread_id, log_stage_timing
from apps.opspilot.metis.llm.agent.tool_execution_planner import ToolExecutionPlanner
from apps.opspilot.metis.llm.common.chat_message import AIMessage
from apps.opspilot.tests.test_deepagent_engine_service import _tool

pytestmark = pytest.mark.unit

_PAYLOAD_SENTINEL = "TOKEN_PAYLOAD_SENTINEL"


def _stage_records(caplog):
    return [record for record in caplog.records if record.name == "opspilot" and record.msg == STAGE_TIMING_LOG]


def _stage_map(caplog):
    return {record.args[0]: record for record in _stage_records(caplog)}


class _Clock:
    def __init__(self):
        self.now = 100.0

    def monotonic(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def test_stage_timing_template_omits_payload_and_renders(caplog):
    caplog.set_level(logging.INFO, logger="opspilot")
    log_stage_timing(
        "planning",
        2500,
        thread_id=f"thread-1\n{_PAYLOAD_SENTINEL}",
        step_count=0,
        model_call_ms=2400,
    )

    records = _stage_records(caplog)
    assert len(records) == 1
    record = records[0]
    assert record.levelno == logging.INFO
    assert record.args == (
        "planning",
        2500,
        bound_thread_id(f"thread-1 {_PAYLOAD_SENTINEL}"),
        0,
        0,
        0,
        0,
        0,
        2400,
        0,
    )
    message = record.getMessage()
    assert message.startswith("event=deepagent_stage_timing stage=planning duration_ms=2500 ")
    assert "step_count=0" in message
    assert "model_call_ms=2400" in message
    assert "\n" not in message
    formatted = logging.Formatter("%(levelname)s %(name)s %(message)s").format(record)
    assert _PAYLOAD_SENTINEL in formatted


@pytest.mark.asyncio
async def test_planner_greeting_logs_empty_steps_and_model_call_ms(monkeypatch, caplog):
    clock = _Clock()
    monkeypatch.setattr("apps.opspilot.metis.llm.agent.stage_timing.time.monotonic", clock.monotonic)
    caplog.set_level(logging.INFO, logger="opspilot")

    class FakeLLM:
        async def ainvoke(self, messages, config=None):
            clock.advance(2.5)
            return AIMessage(content='{"goal":"问候","steps":[]}')

    tools = [_tool("cmdb_search_instances"), _tool("monitor_query_metrics")]
    plan = await ToolExecutionPlanner(FakeLLM()).plan(
        f"你好 {_PAYLOAD_SENTINEL}",
        tools,
        thread_id="thread-hello",
    )

    assert plan.steps == []
    record = _stage_map(caplog)["planning"]
    assert record.args[1] == 2500
    assert record.args[2] == "thread-hello"
    assert record.args[3] == 0
    assert record.args[8] == 2500
    rendered = record.getMessage()
    assert _PAYLOAD_SENTINEL not in rendered
    assert _PAYLOAD_SENTINEL not in logging.Formatter("%(message)s").format(record)


@pytest.mark.asyncio
async def test_planner_retry_counts_both_model_calls(monkeypatch, caplog):
    clock = _Clock()
    monkeypatch.setattr("apps.opspilot.metis.llm.agent.stage_timing.time.monotonic", clock.monotonic)
    caplog.set_level(logging.INFO, logger="opspilot")
    calls = []

    class FakeLLM:
        async def ainvoke(self, messages, config=None):
            calls.append(messages)
            clock.advance(1.0 if len(calls) == 1 else 2.0)
            if len(calls) == 1:
                return AIMessage(content="It looks like your message came through empty!")
            return AIMessage(content='{"goal":"问候","steps":[]}')

    plan = await ToolExecutionPlanner(FakeLLM()).plan("你好", [_tool("cmdb_search_instances")])
    assert plan.steps == []
    record = _stage_map(caplog)["planning"]
    assert record.args[6] == 1
    assert record.args[8] == 3000


def test_planner_objective_language_follows_locale():
    planner = ToolExecutionPlanner(None)
    assert "objective in English" in planner._system_prompt("en")
    assert "简体中文" in planner._system_prompt("zh-Hans")
