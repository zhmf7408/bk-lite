"""本地工具壳要给出和原来一样的参数说明，并按调用方式返回结果。"""

import copy

from apps.opspilot.metis.llm.common.tool_shell import tool


class RunnableConfig:
    pass


@tool
def lookup(query: str, config: RunnableConfig = None) -> str:
    """按关键字查询。"""
    return f"{query}:{config['marker']}"


@tool(response_format="content_and_artifact")
def pair(query: str):
    """返回正文和附件。"""
    return query, {"id": 1}


@tool(parse_docstring=True)
def documented(url: str, timeout: int = 120):
    """打开页面。

    Args:
        url: 页面地址。
        timeout: 等待秒数。
    """
    return url


@tool
def browser(url: str, config: dict | None = None):
    """浏览器参数里的 config 是业务字段。"""
    return {"url": url, "config": config}


def test_runtime_config_is_injected_and_omitted_from_the_schema():
    schema = lookup.args_schema.model_json_schema()
    assert "config" not in schema["properties"]
    assert schema["required"] == ["query"]
    assert lookup.invoke({"query": "cpu"}, config={"marker": "live"}) == "cpu:live"


def test_plain_call_returns_the_value_and_tool_call_keeps_the_artifact():
    assert pair.invoke({"query": "ok"}) == "ok"
    result = pair.invoke({"type": "tool_call", "id": "c1", "args": {"query": "ok"}})
    assert result.content == "ok"
    assert result.artifact == {"id": 1}
    assert result.status == "success"
    assert result.tool_call_id == "c1"


def test_docstring_args_become_schema_descriptions():
    props = documented.args_schema.model_json_schema()["properties"]
    assert props["url"]["description"] == "页面地址。"
    assert props["timeout"]["description"] == "等待秒数。"
    assert documented.args_schema.model_json_schema()["required"] == ["url"]


def test_business_config_stays_in_the_schema():
    assert "config" in browser.args_schema.model_json_schema()["properties"]
    assert browser.invoke({"url": "https://example.test", "config": {"session": "a"}})["config"]["session"] == "a"


def test_prompt_append_does_not_change_the_original_tool():
    clone = copy.deepcopy(documented)
    clone.description += "\n补充"
    assert "补充" not in documented.description
    assert clone.description.endswith("补充")
