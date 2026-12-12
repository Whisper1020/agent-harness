import json

import pytest

from agent_harness.core.messages import (
    AssistantMessage,
    SystemMessage,
    TextBlock,
    ToolCallBlock,
    ToolResultMessage,
    UserMessage,
)
from agent_harness.llm.adapters.openai_completions import _history
from agent_harness.llm.errors import ModelProtocolError
from agent_harness.llm.types import ModelContext

text = TextBlock(text="a")
call = ToolCallBlock(id="1", name="lookup", arguments={"p": 1})
bad = ToolCallBlock(id="2", name="search", arguments=None, raw_arguments="{")
ask = AssistantMessage(content=[call])
result = ToolResultMessage(tool_call_id="1", tool_name="lookup", content=[text])


def test_message_history():
    context = ModelContext(
        messages=[
            SystemMessage(content=[text]),
            UserMessage(content=[text, text]),
            AssistantMessage(content=[text]),
            AssistantMessage(content=[text, call, text, bad]),
            ToolResultMessage(
                tool_call_id="2", tool_name="search", content=[text], is_error=True
            ),
            result,
        ]
    )
    snapshot = context.model_dump()
    system, user, reply, mixed, error, ok = _history(context)
    assert context.model_dump() == snapshot
    assert [system, user, reply] == [
        {"role": r, "content": s}
        for r, s in [("system", "a"), ("user", "aa"), ("assistant", "a")]
    ]
    assert mixed["content"] == "aa"
    first, second = mixed["tool_calls"]
    assert first["id"] == "1" and json.loads(first["function"]["arguments"]) == {"p": 1}
    assert second == {
        "id": "2",
        "type": "function",
        "function": {"name": "search", "arguments": "{"},
    }
    assert error == {
        "role": "tool",
        "tool_call_id": "2",
        "content": "Tool execution failed: a",
    }
    assert ok == {"role": "tool", "tool_call_id": "1", "content": "a"}
    assert _history(ModelContext(messages=[ask, result]))[0]["content"] is None


@pytest.mark.parametrize(
    "history",
    [
        [ask],
        [result],
        [ask, result, result],
        [ask, UserMessage(content=[])],
        [ask, result, ask, result],
        [AssistantMessage(content=[call, call]), result],
        [ask, result.model_copy(update={"tool_name": "other"})],
    ],
)
def test_incompatible_history(history):
    with pytest.raises(ModelProtocolError):
        _history(ModelContext(messages=history))
