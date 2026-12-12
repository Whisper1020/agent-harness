import json
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from pydantic import ValidationError

from agent_harness.core.messages import (
    AssistantMessage,
    SystemMessage,
    TextBlock,
    ToolCallBlock,
    ToolResultMessage,
    Usage,
    UserMessage,
    message_adapter,
)


def test_message_defaults():
    before = datetime.now(UTC)
    first = UserMessage(content=[])
    second = UserMessage(content=[])
    assert before <= first.timestamp <= datetime.now(UTC)
    assert first.timestamp.utcoffset() == timedelta(0)
    assert UUID(first.id).version == UUID(second.id).version == 4
    assert first.id != second.id


def test_naive_timestamp_rejected():
    with pytest.raises(ValidationError):
        UserMessage(content=[], timestamp=datetime(2026, 1, 1))


text = TextBlock(text="hello")
call = ToolCallBlock(id="a", name="lookup", arguments={})
nested = {"items": [1, None, {"flags": [True, False], "score": 1.5}], "q": "weather"}
second_call = ToolCallBlock(id="b", name="search", arguments=nested)


@pytest.mark.parametrize(
    ("role", "message"),
    [
        ("system", SystemMessage(content=[text])),
        ("user", UserMessage(content=[text])),
        ("assistant", AssistantMessage(content=[text])),
        ("assistant", AssistantMessage(content=[call])),
        (
            "assistant",
            AssistantMessage(
                content=[call, text, second_call],
                model="test-model",
                provider="test-provider",
                usage=Usage(input_tokens=5),
                stop_reason="tool_calls",
            ),
        ),
        (
            "tool",
            ToolResultMessage(tool_call_id="a", tool_name="lookup", content=[text]),
        ),
    ],
)
def test_json_round_trip(role, message):
    wire = message_adapter.dump_json(message)
    payload = json.loads(wire)
    assert payload["role"] == role
    assert payload["content"] == [block.model_dump() for block in message.content]
    restored = message_adapter.validate_json(wire)
    assert type(restored) is type(message)
    assert [type(block) for block in restored.content] == [
        type(block) for block in message.content
    ]
    assert restored == message
    assert restored.id == message.id
    assert restored.timestamp == message.timestamp


def test_mixed_content_preserves_original_input():
    message = AssistantMessage(content=[call, text, second_call])
    blocks = json.loads(message_adapter.dump_json(message))["content"]
    assert [block["type"] for block in blocks] == ["tool_call", "text", "tool_call"]
    assert (blocks[0]["id"], blocks[2]["id"]) == ("a", "b")
    assert blocks[2]["arguments"] == nested


@pytest.mark.parametrize(
    "fields",
    [
        {"role": "system"},
        {"role": "user"},
        {"role": "tool", "tool_call_id": "a", "tool_name": "lookup"},
    ],
)
def test_text_only_roles_reject_tool_calls(fields):
    with pytest.raises(ValidationError):
        message_adapter.validate_python({**fields, "content": [call.model_dump()]})


@pytest.mark.parametrize(
    "payload",
    [
        {"role": "other", "content": []},
        {"content": []},
        {"role": "assistant", "content": [{"type": "image", "text": "hello"}]},
        {"role": "assistant", "content": [{"text": "missing discriminator"}]},
        {"role": "assistant", "content": [], "stop_reason": "cancelled"},
        {"role": "user", "content": [], "session_id": "unexpected"},
        {"role": "user", "content": [{"type": "text", "text": "hi", "name": "extra"}]},
    ],
)
def test_invalid_message_rejected(payload):
    with pytest.raises(ValidationError):
        message_adapter.validate_json(json.dumps(payload))


@pytest.mark.parametrize("raw", ["", "{broken", "[1, 2]"])
def test_raw_tool_arguments_round_trip(raw):
    failed = ToolCallBlock(id="b", name="lookup", arguments=None, raw_arguments=raw)
    message = AssistantMessage(content=[call, failed])
    empty, unparsed = message_adapter.validate_json(
        message_adapter.dump_json(message)
    ).content
    assert empty.arguments == {}
    assert empty.raw_arguments is None
    assert unparsed.arguments is None
    assert unparsed.raw_arguments == raw


@pytest.mark.parametrize(
    "arguments", [None, [], {"value": object()}, {"n": float("nan")}]
)
def test_invalid_tool_arguments(arguments):
    with pytest.raises(ValidationError):
        ToolCallBlock(id="a", name="lookup", arguments=arguments)


@pytest.mark.parametrize("number", [float("nan"), float("inf"), float("-inf")])
def test_nested_nonfinite_python_argument_rejected(number):
    block = {**call.model_dump(), "arguments": {"items": [{"value": number}]}}
    with pytest.raises(ValidationError):
        message_adapter.validate_python({"role": "assistant", "content": [block]})


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity", "1e400", "-1e400"])
def test_nested_nonfinite_json_argument_rejected(literal):
    wire = (
        '{"role":"assistant","content":[{"type":"tool_call","id":"a","name":"lookup",'
        '"arguments":{"items":[{"value":' + literal + "}]}}]}"
    )
    with pytest.raises(ValidationError):
        message_adapter.validate_json(wire)


def test_nested_null_and_finite_number_preserved():
    arguments = {"items": [{"missing": None, "value": 1.5}]}
    block = {**call.model_dump(), "arguments": arguments}
    payload = {"role": "assistant", "content": [block]}
    for message in (
        message_adapter.validate_python(payload),
        message_adapter.validate_json(json.dumps(payload)),
    ):
        assert (
            json.loads(message_adapter.dump_json(message))["content"][0]["arguments"]
            == arguments
        )


@pytest.mark.parametrize("field", ["input_tokens", "output_tokens"])
@pytest.mark.parametrize("value", [-1, True, False, "2", 1.0])
def test_usage_rejects_invalid_counts(field, value):
    with pytest.raises(ValidationError):
        Usage.model_validate({field: value})
    with pytest.raises(ValidationError):
        Usage.model_validate_json(json.dumps({field: value}))


def test_usage_distinguishes_unknown_from_zero():
    assert Usage().input_tokens is None
    assert Usage(output_tokens=None).output_tokens is None
    assert Usage(input_tokens=0, output_tokens=0).model_dump() == {
        "input_tokens": 0,
        "output_tokens": 0,
    }
