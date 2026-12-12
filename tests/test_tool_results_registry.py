import json
import subprocess
import sys

import pytest
from pydantic import ValidationError

from agent_harness.core.messages import TextBlock, ToolCallBlock
from agent_harness.tools import (
    ToolRegistry,
    ToolResult,
    normalize_result,
    to_tool_result_message,
    tool,
)
from agent_harness.tools.errors import (
    ToolExecutionError,
    ToolNotFoundError,
    ToolRegistrationError,
)


def test_tools_import_independently_of_llm():
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            "import sys, agent_harness.tools; "
            "assert 'agent_harness.llm' not in sys.modules and 'openai' not in sys.modules",
        ],
        check=True,
    )


@pytest.mark.parametrize(
    "value", ["text", 1, 2.5, False, True, {"x": [None, 2]}, [1, 2], None]
)
def test_normalized_values(value):
    result = normalize_result(value)
    assert not result.is_error and result.details is None
    text = result.content[0].text
    assert (text if isinstance(value, str) else json.loads(text)) == value


@pytest.mark.parametrize(
    "value", [float("inf"), [float("nan")], {"nested": {1: 2}}, object(), (1, 2)]
)
def test_invalid_result(value):
    with pytest.raises(ToolExecutionError):
        normalize_result(value)


def test_result_metadata_and_isolation():
    result = ToolResult(
        content=[TextBlock(text="failed")], details={"local": [1]}, is_error=True
    )
    msg = to_tool_result_message(
        ToolCallBlock(id="abc", name="f", arguments={}), normalize_result(result)
    )
    result.content[0].text = "changed"
    assert msg.content[0].text == "failed" and msg.is_error
    assert (msg.tool_call_id, msg.tool_name) == (
        "abc",
        "f",
    ) and "details" not in msg.model_dump()
    assert normalize_result(result).details == {"local": [1]}
    with pytest.raises(ValidationError):
        ToolResult(content=[], details={"x": [float("nan")]})


def test_registry_and_snapshots():
    @tool
    def a():
        return 1

    @tool
    def b(x: int):
        return x

    reg = ToolRegistry()
    reg.register(a)
    reg.register(b)
    assert reg.contains("a") and reg.get("a") is a
    assert not ToolRegistry().contains("a")
    with pytest.raises(ToolRegistrationError):
        reg.register(a)
    with pytest.raises(ToolRegistrationError):
        reg.select(["a", "a"])
    with pytest.raises(ToolNotFoundError):
        reg.select(["missing"])
    with pytest.raises(ToolNotFoundError):
        reg.unregister("missing")
    with pytest.raises(ToolNotFoundError):
        reg.get("missing")
    active = reg.select(["b", "a"])
    assert reg.select([]).list_names() == []
    assert reg.select(["a"]).list_names() == ["a"]
    assert reg.list_names() == ["a", "b"] and reg.list_tools() == [a, b]
    reg.list_tools().clear()
    reg.unregister("b")
    active.list_names().clear()
    defs = active.get_definitions()
    defs[0].parameters["properties"]["x"]["type"] = "string"
    defs[0].name = "changed"
    assert active.list_names() == ["b", "a"] and active.get("b") is b
    assert (
        active.get_definitions()[0].parameters["properties"]["x"]["type"] == "integer"
    )
    assert reg.list_names() == ["a"]
