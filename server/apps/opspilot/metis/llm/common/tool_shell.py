"""本地工具壳。Codex 只读名称、说明、JSON Schema 和 invoke。"""

import asyncio
import copy
import functools
import inspect
import json
import textwrap
from typing import Any, Callable, get_args, get_origin, get_type_hints

from pydantic import BaseModel, ConfigDict, Field, create_model
from pydantic.fields import FieldInfo

from apps.opspilot.metis.llm.common.chat_message import ToolMessage


class RunnableConfig:
    """工具运行时配置。这个名字用来把参数从 schema 里拿掉。"""


class BaseTool:
    """工具类型标记。调用方传入的是 StructuredTool。"""


class ToolArgsModel(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    @classmethod
    def schema(cls, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return cls.model_json_schema()


class StructuredTool:
    def __init__(
        self,
        *,
        name: str,
        description: str,
        func: Callable[..., Any] | None,
        coroutine: Callable[..., Any] | None,
        args_schema: type[BaseModel],
        response_format: str,
        return_direct: bool,
    ) -> None:
        self.name = name
        self.description = description
        self.func = func
        self.coroutine = coroutine
        self.args_schema = args_schema
        self.response_format = response_format
        self.return_direct = return_direct
        self.metadata: dict[str, Any] = {}

    @property
    def args(self) -> dict[str, Any]:
        return dict(self.args_schema.model_json_schema().get("properties") or {})

    @property
    def tool_call_schema(self) -> type[BaseModel]:
        return self.args_schema

    def __deepcopy__(self, memo: dict[int, Any]) -> "StructuredTool":
        clone = copy.copy(self)
        clone.metadata = copy.deepcopy(self.metadata, memo)
        clone.description = self.description
        memo[id(self)] = clone
        return clone

    @classmethod
    def from_function(
        cls,
        func: Callable[..., Any] | None = None,
        coroutine: Callable[..., Any] | None = None,
        name: str | None = None,
        description: str | None = None,
        return_direct: bool = False,
        args_schema: type[BaseModel] | None = None,
        infer_schema: bool = True,
        *,
        response_format: str = "content",
        parse_docstring: bool = False,
        error_on_invalid_docstring: bool = False,
        **kwargs: Any,
    ) -> "StructuredTool":
        source = func or coroutine
        if source is None:
            raise ValueError("Function and/or coroutine must be provided")
        tool_name = name or source.__name__
        summary, arg_descriptions = _argument_descriptions(
            source,
            parse_docstring=parse_docstring,
            error_on_invalid_docstring=error_on_invalid_docstring,
        )
        if args_schema is None and infer_schema:
            args_schema = _schema_from_function(tool_name, source, arg_descriptions, summary)
        if args_schema is None:
            args_schema = create_model(tool_name, __base__=ToolArgsModel)
        if description is not None:
            text = description
        elif parse_docstring:
            text = summary
        else:
            text = textwrap.dedent(source.__doc__ or "").strip()
        if not str(text or "").strip():
            raise ValueError("Function must have a docstring if description not provided.")
        return cls(
            name=tool_name,
            description=str(text).strip(),
            func=func,
            coroutine=coroutine,
            args_schema=args_schema,
            response_format=response_format,
            return_direct=return_direct,
        )

    def invoke(self, tool_input: Any, config: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        arguments, tool_call_id = _split_input(tool_input)
        outcome = self._call(self.func, self.coroutine, arguments, config, sync=True)
        return _present(self, outcome, tool_call_id)

    async def ainvoke(self, tool_input: Any, config: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        arguments, tool_call_id = _split_input(tool_input)
        outcome = await self._acall(arguments, config)
        return _present(self, outcome, tool_call_id)

    def _call(
        self,
        func: Callable[..., Any] | None,
        coroutine: Callable[..., Any] | None,
        arguments: dict[str, Any],
        config: dict[str, Any] | None,
        *,
        sync: bool,
    ) -> Any:
        bound = _bound_arguments(self, func or coroutine, arguments, config)
        if func is not None:
            return func(**bound)
        if coroutine is None:
            raise TypeError(f"工具 {self.name} 没有可调用的函数")
        return asyncio.run(coroutine(**bound))

    async def _acall(self, arguments: dict[str, Any], config: dict[str, Any] | None) -> Any:
        source = self.coroutine or self.func
        bound = _bound_arguments(self, source, arguments, config)
        if self.coroutine is not None:
            return await self.coroutine(**bound)
        if self.func is None:
            raise TypeError(f"工具 {self.name} 没有可调用的函数")
        return await asyncio.get_running_loop().run_in_executor(None, functools.partial(self.func, **bound))


def tool(
    name_or_callable: str | Callable[..., Any] | None = None,
    runnable: Any = None,
    *args: Any,
    description: str | None = None,
    return_direct: bool = False,
    args_schema: type[BaseModel] | None = None,
    infer_schema: bool = True,
    response_format: str = "content",
    parse_docstring: bool = False,
    error_on_invalid_docstring: bool = True,
    extras: dict[str, Any] | None = None,
) -> Any:
    if args:
        raise ValueError("Too many arguments for tool decorator.")
    if runnable is not None:
        raise ValueError("Runnable tools are not supported.")

    def decorate(func: Callable[..., Any], tool_name: str) -> StructuredTool:
        coroutine = func if inspect.iscoroutinefunction(func) else None
        plain = None if coroutine is not None else func
        return StructuredTool.from_function(
            func=plain,
            coroutine=coroutine,
            name=tool_name,
            description=description,
            return_direct=return_direct,
            args_schema=args_schema,
            infer_schema=infer_schema,
            response_format=response_format,
            parse_docstring=parse_docstring,
            error_on_invalid_docstring=error_on_invalid_docstring,
        )

    if callable(name_or_callable):
        return decorate(name_or_callable, name_or_callable.__name__)
    if isinstance(name_or_callable, str):

        def named(func: Callable[..., Any]) -> StructuredTool:
            return decorate(func, name_or_callable)

        return named

    def partial(func: Callable[..., Any]) -> StructuredTool:
        return decorate(func, func.__name__)

    return partial


def _argument_descriptions(
    func: Callable[..., Any],
    *,
    parse_docstring: bool,
    error_on_invalid_docstring: bool,
) -> tuple[str, dict[str, str]]:
    docstring = inspect.getdoc(func) or ""
    if parse_docstring:
        summary, arg_descriptions = _parse_google_docstring(
            docstring,
            list(inspect.signature(func).parameters),
            error_on_invalid_docstring=error_on_invalid_docstring,
        )
    else:
        summary = docstring
        arg_descriptions = {}
    try:
        hints = get_type_hints(func, include_extras=True)
    except Exception:
        hints = {}
    for arg_name, arg_type in hints.items():
        if arg_name in arg_descriptions:
            continue
        described = _annotation_description(arg_type)
        if described:
            arg_descriptions[arg_name] = described
    return summary, arg_descriptions


def _parse_google_docstring(
    docstring: str,
    args: list[str],
    *,
    error_on_invalid_docstring: bool,
) -> tuple[str, dict[str, str]]:
    if docstring:
        blocks = docstring.split("\n\n")
        filtered = {arg for arg in args if arg not in {"run_manager", "callbacks", "runtime", "return"}}
        if error_on_invalid_docstring and filtered and (len(blocks) < 2 or not any(block.startswith("Args:") for block in blocks[1:])):
            raise ValueError("Found invalid Google-Style docstring.")
        descriptors = []
        args_block = None
        past_descriptors = False
        for block in blocks:
            if block.startswith("Args:"):
                args_block = block
                break
            if block.startswith(("Returns:", "Example:")):
                past_descriptors = True
            elif not past_descriptors:
                descriptors.append(block)
        summary = " ".join(descriptors).strip()
    else:
        if error_on_invalid_docstring:
            raise ValueError("Found invalid Google-Style docstring.")
        summary = ""
        args_block = None
    arg_descriptions: dict[str, str] = {}
    if args_block:
        arg = None
        for line in args_block.split("\n")[1:]:
            if ":" in line:
                arg, desc = line.split(":", maxsplit=1)
                arg = arg.strip()
                arg_name, _, annotations = arg.partition(" ")
                if annotations.startswith("(") and annotations.endswith(")"):
                    arg = arg_name
                arg_descriptions[arg] = desc.strip()
            elif arg:
                arg_descriptions[arg] += " " + line.strip()
    for docstring_arg in arg_descriptions:
        if docstring_arg not in args:
            raise ValueError(f"Arg {docstring_arg} in docstring not found in function signature.")
    return summary, arg_descriptions


def _annotation_description(annotation: Any) -> str:
    if get_origin(annotation) is not None and str(get_origin(annotation)).endswith("Annotated"):
        for item in get_args(annotation)[1:]:
            if isinstance(item, str) and item:
                return item
            if isinstance(item, FieldInfo) and item.description:
                return item.description
    return ""


def _schema_from_function(name: str, func: Callable[..., Any], descriptions: dict[str, str], summary: str) -> type[BaseModel]:
    try:
        hints = get_type_hints(func, include_extras=True)
    except Exception:
        hints = {}
    fields: dict[str, Any] = {}
    for param_name, param in inspect.signature(func).parameters.items():
        if param_name in {"self", "cls"} or param.kind in {param.VAR_POSITIONAL, param.VAR_KEYWORD}:
            continue
        annotation = hints.get(param_name, param.annotation)
        if _hidden_parameter(param_name, annotation):
            continue
        if annotation is inspect.Parameter.empty:
            annotation = Any
        described = descriptions.get(param_name) or ""
        if isinstance(param.default, FieldInfo):
            field = param.default
            if described and not field.description:
                field = Field(default=field.default, description=described)
            fields[param_name] = (annotation, field)
            continue
        default = ... if param.default is inspect.Parameter.empty else param.default
        if described:
            if default is ...:
                fields[param_name] = (annotation, Field(description=described))
            else:
                fields[param_name] = (annotation, Field(default=default, description=described))
        else:
            fields[param_name] = (annotation, default)
    model = create_model(name, __base__=ToolArgsModel, **fields)
    model.__doc__ = summary
    return model


def _is_runnable_config(annotation: Any) -> bool:
    if isinstance(annotation, str):
        return annotation == "RunnableConfig" or annotation.endswith(".RunnableConfig")
    return getattr(annotation, "__name__", "") == "RunnableConfig"


def _hidden_parameter(name: str, annotation: Any) -> bool:
    if name in {"callbacks", "run_manager"}:
        return True
    return _is_runnable_config(annotation)


def _resolved_hints(func: Callable[..., Any]) -> dict[str, Any]:
    try:
        return get_type_hints(func, include_extras=True)
    except Exception:
        return {}


def _split_input(tool_input: Any) -> tuple[dict[str, Any], str | None]:
    if isinstance(tool_input, dict) and tool_input.get("type") == "tool_call":
        arguments = tool_input.get("args") or {}
        if not isinstance(arguments, dict):
            raise TypeError("tool_call.args 必须是对象")
        call_id = tool_input.get("id") or tool_input.get("tool_call_id")
        return dict(arguments), None if call_id is None else str(call_id)
    if isinstance(tool_input, dict):
        return dict(tool_input), None
    raise TypeError(f"工具入参必须是对象，收到 {type(tool_input).__name__}")


def _bound_arguments(
    tool_obj: StructuredTool,
    func: Callable[..., Any] | None,
    arguments: dict[str, Any],
    config: dict[str, Any] | None,
) -> dict[str, Any]:
    validated = tool_obj.args_schema.model_validate(arguments)
    bound = validated.model_dump()
    if func is None:
        return bound
    accepted = inspect.signature(func).parameters
    if any(param.kind == param.VAR_KEYWORD for param in accepted.values()):
        result = dict(bound)
    else:
        result = {key: value for key, value in bound.items() if key in accepted}
    hints = _resolved_hints(func)
    for name, param in accepted.items():
        annotation = hints.get(name, param.annotation)
        if _hidden_parameter(name, annotation):
            result[name] = config
    return result


def _present(tool_obj: StructuredTool, outcome: Any, tool_call_id: str | None) -> Any:
    artifact = None
    content = outcome
    if tool_obj.response_format == "content_and_artifact":
        if not isinstance(outcome, tuple) or len(outcome) != 2:
            raise ValueError("content_and_artifact 工具必须返回 (content, artifact)")
        content, artifact = outcome
    if tool_call_id is None:
        return content
    if not isinstance(content, str):
        content = _json_text(content)
    return ToolMessage(content, name=tool_obj.name, tool_call_id=tool_call_id, artifact=artifact, status="success")


def _json_text(content: Any) -> str:
    try:
        return json.dumps(content, ensure_ascii=False)
    except TypeError:
        return str(content)
