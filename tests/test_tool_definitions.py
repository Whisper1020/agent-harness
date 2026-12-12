import asyncio
from enum import Enum
from pathlib import Path
from typing import Annotated, Literal

import pytest
from pydantic import BaseModel, Field

from agent_harness.core.messages import ToolCallBlock
from agent_harness.tools import (
    Tool,
    ToolArgs,
    ToolContext,
    ToolExecutor,
    ToolRegistry,
    tool,
)
from agent_harness.tools.errors import ToolDefinitionError, ToolValidationError


class Child(ToolArgs):
    value: int


class Mode(Enum):
    ADD = "add"


def test_decorator_signature():
    @tool(name="combine", description="Combine values.")
    def combine(
        child: Child,
        choice: Literal["x"],
        count: Annotated[int, Field(gt=0, description="Count")],
        optional: str | None,
        values: list[int],
        mapping: dict[str, bool],
        mode: Mode,
        context: str = "normal",
        *,
        runtime: ToolContext,
    ):
        assert isinstance(child, Child)
        assert mode is Mode.ADD
        return [child.value, count, optional, context, str(runtime.cwd)]

    schema = combine.definition.parameters
    assert schema["properties"]["count"]["description"] == "Count"
    assert "optional" in schema["required"] and "context" not in schema["required"]
    assert "runtime" not in schema["properties"] and "$defs" in schema
    assert combine.definition.description == "Combine values."
    inputs = dict(
        child={"value": 3},
        choice="x",
        count=1,
        optional=None,
        values=[],
        mapping={},
        mode="add",
    )
    validated = combine.validator.validate(inputs)
    ctx = ToolContext(Path.cwd())
    assert asyncio.run(combine.handler(validated, ctx)) == [
        3,
        1,
        None,
        "normal",
        str(ctx.cwd),
    ]
    for changes in [
        {"count": 0},
        {"count": "1"},
        {"unknown": True},
        {"optional": 5},
        {"child": {"value": "3"}},
    ]:
        with pytest.raises(ToolValidationError):
            combine.validator.validate({**inputs, **changes})


def test_model_respects_custom_coercion_and_defaults():
    class Arguments(BaseModel):
        child: Child
        count: int = 2

    def handler(args: Arguments, *, ctx: ToolContext):
        assert isinstance(args.child, Child)
        return args.count + args.child.value

    built = Tool.from_model(
        name="sum", description="sum", args_model=Arguments, handler=handler
    )
    for raw, expected in [
        ({"child": {"value": 3}}, 5),
        ({"child": {"value": 3}, "count": "4"}, 7),
    ]:
        args = built.validator.validate(raw)
        assert asyncio.run(built.handler(args, ToolContext(Path.cwd()))) == expected


def test_manual_schema_local_refs_defaults_and_extra():
    def handler(*, ctx: ToolContext, **kwargs):
        return kwargs

    schema = {
        "type": "object",
        "$defs": {"n": {"type": "integer"}},
        "properties": {"a": {"$ref": "#/$defs/n", "default": 2}},
        "additionalProperties": True,
    }
    built = Tool.from_schema(
        name="raw", description="raw", parameters=schema, handler=handler
    )
    schema["$defs"]["n"]["type"] = "string"
    assert built.definition.parameters["$defs"]["n"]["type"] == "integer"
    assert built.validator.validate({}) == {}
    raw = {"extra": {"x": [1]}}
    args = built.validator.validate(raw)
    args["extra"]["x"].append(2)
    assert raw == {"extra": {"x": [1]}}
    with pytest.raises(ToolValidationError):
        built.validator.validate({"a": "2"})


@pytest.mark.parametrize(
    "change",
    [
        {"type": "array"},
        {"properties": []},
        {"properties": {"a": {"type": "bad"}}},
        {"properties": {"a": {"$ref": "https://external.invalid/schema"}}},
        {"properties": {"a": {"$ref": "file:///missing.json"}}},
        {"properties": {"a": {"$ref": "#/$defs/missing"}}},
        {"properties": {"ctx": {"type": "string"}}},
    ],
)
def test_invalid_manual_definition(change):
    def handler(*, ctx: ToolContext, **kwargs):
        pytest.fail("creation executed handler")

    with pytest.raises(ToolDefinitionError):
        Tool.from_schema(
            name="x",
            description="",
            parameters={"type": "object", **change},
            handler=handler,
        )


def test_invalid_signatures():
    def variadic(*args: int):
        pass

    def kw(**kwargs: int):
        pass

    def positional(a: int, /):
        pass

    def untyped(a):
        pass

    def contexts(a: ToolContext, b: ToolContext):
        pass

    def gen():
        yield 1

    async def agen():
        yield 1

    for func in [variadic, kw, positional, untyped, contexts, gen, agen]:
        with pytest.raises(ToolDefinitionError):
            tool(func)

    class Conflict(ToolArgs):
        ctx: str

    def conflict(args: Conflict, ctx: ToolContext):
        pass

    with pytest.raises(ToolDefinitionError):
        Tool.from_model(
            name="bad", description="", args_model=Conflict, handler=conflict
        )
    with pytest.raises(ToolDefinitionError):
        Tool.from_model(
            name="bad", description="", args_model=Child, handler=untyped_bad_signature
        )
    with pytest.raises(ToolDefinitionError):
        Tool.from_schema(
            name="bad", description="", parameters={"type": "object"}, handler=untyped
        )


def untyped_bad_signature(a, b):
    pass


def test_manual_schema_validation_and_binding():
    def handler(a):
        pytest.fail("validation ran the handler")

    params = {
        "type": "object",
        "properties": {"a": {"type": "integer"}},
        "required": ["a"],
        "additionalProperties": False,
    }
    built = Tool.from_schema(
        name="f", description="", parameters=params, handler=handler
    )
    for raw in ({}, {"a": True}, {"a": 1, "extra": 2}):
        with pytest.raises(ToolValidationError):
            built.validator.validate(raw)
    params["additionalProperties"] = True
    open_schema = Tool.from_schema(
        name="f", description="", parameters=params, handler=handler
    )
    with pytest.raises(ToolValidationError, match="bind"):
        open_schema.validator.validate({"a": 1, "unknown": 2})


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["manual", "model", "decorator"])
async def test_execution_context_bound_by_type(mode, tmp_path):
    calls = []

    class Args(ToolArgs):
        context: str

    async def from_model(args: Args, runtime: ToolContext):
        calls.append((args.context, runtime.cwd))

    def from_kwargs(context: str, runtime: ToolContext):
        calls.append((context, runtime.cwd))

    if mode == "manual":
        built = Tool.from_schema(
            name="run",
            description="",
            parameters={
                "type": "object",
                "properties": {"context": {"type": "string"}},
                "required": ["context"],
            },
            handler=from_kwargs,
        )
    elif mode == "model":
        built = Tool.from_model(
            name="run", description="", args_model=Args, handler=from_model
        )
    else:
        built = tool(name="run")(from_kwargs)
    registry = ToolRegistry()
    registry.register(built)
    active = registry.select(["run"])
    cwd = Path.cwd()
    for directory in [tmp_path, tmp_path / "another"]:
        ctx = ToolContext(directory)
        for raw in [{"context": "data", "runtime": {}}, {"context": "data"}]:
            result = await ToolExecutor().execute(
                ToolCallBlock(id="id", name="run", arguments=raw), active, ctx
            )
            assert result.is_error == ("runtime" in raw)
    assert calls == [("data", tmp_path), ("data", tmp_path / "another")]
    assert Path.cwd() == cwd
