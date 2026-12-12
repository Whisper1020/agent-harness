import asyncio
import json
import runpy
from contextlib import aclosing
from pathlib import Path

import httpx
import openai
import pytest

from agent_harness.config import AppConfig
from agent_harness.core.messages import (
    TextBlock,
    ToolCallBlock,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from agent_harness.core.tool_types import ToolDefinition
from agent_harness.llm.client import ModelClient
from agent_harness.llm.errors import (
    CredentialError,
    ModelProtocolError,
    ModelRequestError,
    ModelStreamError,
)
from agent_harness.llm.events import (
    StreamDoneEvent,
    StreamStartEvent,
    ToolCallDeltaEvent,
)
from agent_harness.llm.types import (
    ModelConfig,
    ModelContext,
    ProviderConfig,
    RequestOptions,
)

pytestmark = pytest.mark.asyncio


async def test_agent_runtime_over_sdk_transport(harness, tmp_path):
    from agent_harness.agent import Agent, AgentConfig, AgentToolResultMessage
    from agent_harness.tools import ToolContext, ToolExecutor, ToolRegistry
    from agent_harness.tools import tool as executable

    client, requests, responses, clients = harness

    @executable
    def double(n: int) -> int:
        return 2 * n

    registry = ToolRegistry()
    registry.register(double)
    agent = Agent(
        AgentConfig(model=model),
        client,
        ToolExecutor(),
        registry.select(["double"]),
        ToolContext(tmp_path),
    )
    responses.extend(
        [
            Body([chunk(tool(0, '{"n":3}', "double", "call-1"), "tool_calls")]),
            Body([chunk({"content": "6"}, "stop")]),
        ]
    )
    result = await agent.run("double three")
    assert (
        result.final_text == "6"
        and result.model_call_count == 2
        and result.tool_call_count == 1
    )
    assert isinstance(result.new_messages[-2], AgentToolResultMessage)
    first, second = [json.loads(request.content) for request in requests]
    assert (
        first["tools"] == second["tools"]
        and first["tools"][0]["function"]["name"] == "double"
    )
    assert second["messages"][-2]["tool_calls"][0]["id"] == "call-1"
    assert second["messages"][-1] == {
        "role": "tool",
        "tool_call_id": "call-1",
        "content": "6",
    }
    assert all(sdk.is_closed() for sdk in clients)


model = ModelConfig(id="wire-model", provider="test")
context = ModelContext(messages=[UserMessage(content=[TextBlock(text="hello")])])


def chunk(delta=None, reason=None):
    return {
        "id": "r",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "served-model",
        "choices": [{"index": 0, "delta": delta or {}, "finish_reason": reason}],
    }


def tool(index, args, name=None, id=None):
    return {
        "tool_calls": [
            {
                "index": index,
                "id": id,
                "type": "function",
                "function": {"name": name, "arguments": args},
            }
        ]
    }


class Body(httpx.AsyncByteStream):
    def __init__(self, chunks, *, wait=False):
        self.chunks = chunks
        self.wait = wait
        self.waiting = asyncio.Event()
        self.closed = False

    async def __aiter__(self):
        for item in self.chunks:
            if isinstance(item, Exception):
                raise item
            if isinstance(item, bytes):
                yield item
                continue
            yield ("data: " + json.dumps(item) + "\n\n").encode()
        if self.wait:
            self.waiting.set()
            await asyncio.Future()
        yield b"data: [DONE]\n\n"

    async def aclose(self):
        self.closed = True


@pytest.fixture
def harness(monkeypatch):
    monkeypatch.setenv("HARNESS_TEST_KEY", "synthetic-key")
    monkeypatch.delenv("OPENAI_CUSTOM_HEADERS", raising=False)
    for key in (
        "OPENAI_ORG_ID",
        "OPENAI_PROJECT_ID",
        "OPENAI_ADMIN_KEY",
        "OPENAI_WEBHOOK_SECRET",
    ):
        monkeypatch.setenv(key, "")
    one = ProviderConfig(
        id="test",
        base_url="https://unit.invalid/v1",
        api_key_env="HARNESS_TEST_KEY",
        api_protocol="openai-completions",
        stream_usage=True,
    )
    other = one.model_copy(update={"id": "unused", "api_key_env": "UNUSED_TEST_KEY"})
    monkeypatch.delenv("UNUSED_TEST_KEY", raising=False)
    config = AppConfig(
        providers={"test": one, "unused": other}, models={"alias": model}
    )
    client = ModelClient(config)
    clients = []
    requests = []
    responses = []

    async def handle(request):
        requests.append(request)
        assert request.url == "https://unit.invalid/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer synthetic-key"
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        if isinstance(response, int):
            return httpx.Response(
                response, json={"error": {"message": "synthetic-key"}}
            )
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=response
        )

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(
        httpx.AsyncClient, "_transport_for_url", lambda self, url: transport
    )
    create = openai.AsyncOpenAI

    def capture(**kwargs):
        sdk = create(**kwargs)
        clients.append(sdk)
        return sdk

    monkeypatch.setattr(openai, "AsyncOpenAI", capture)
    return client, requests, responses, clients


async def test_interleaving(harness):
    client, requests, responses, clients = harness
    body = Body(
        [
            chunk({"content": "a"}),
            chunk({"content": "b"}),
            chunk(tool(7, '{"a":', "mul", "id")),
            chunk(tool(2, "{")),
            chunk(tool(7, "5}", "tiply", "-1")),
            chunk(tool(2, "}", "other", "id-2")),
            chunk({"content": "tail"}, "tool_calls"),
            {
                **chunk(),
                "choices": [],
                "usage": {
                    "prompt_tokens": 3,
                    "completion_tokens": 4,
                    "total_tokens": 7,
                },
            },
        ]
    )
    responses.append(body)
    definition = ToolDefinition(
        name="multiply", description="multiply", parameters={"type": "object"}
    )
    input_context = ModelContext(messages=context.messages, tools=[definition])
    options = RequestOptions(
        max_tokens=4, timeout=7, max_retries=0, temperature=0, tool_choice="auto"
    )
    selected = model.model_copy(
        update={"disable_thinking": True, "output_token_field": "max_completion_tokens"}
    )
    events = [e async for e in client.stream(selected, input_context, options)]
    assert [e.content_index for e in events[1:-1]] == [0, 0, 1, 2, 1, 2, 3]
    assert isinstance(events[0], StreamStartEvent) and isinstance(
        events[-1], StreamDoneEvent
    )
    assert (
        sum(isinstance(e, StreamStartEvent) for e in events)
        == sum(isinstance(e, StreamDoneEvent) for e in events)
        == 1
    )
    deltas = [e for e in events if isinstance(e, ToolCallDeltaEvent)]
    assert [(e.tool_name, e.tool_call_id, e.arguments_delta) for e in deltas] == [
        ("mul", "id", '{"a":'),
        (None, None, "{"),
        ("multiply", "id-1", "5}"),
        ("other", "id-2", "}"),
    ]
    msg = events[-1].message
    assert (
        msg.id == events[0].message_id
        and msg.model == "served-model"
        and msg.provider == "test"
    )
    assert (
        msg.usage == Usage(input_tokens=3, output_tokens=4)
        and msg.stop_reason == "tool_calls"
    )
    head, first, second, tail = msg.content
    assert (head.text, first.arguments, second.arguments, tail.text) == (
        "ab",
        {"a": 5},
        {},
        "tail",
    )
    assert body.closed and clients[0].is_closed()
    assert clients[0].timeout == 7 and clients[0].max_retries == 0
    assert json.loads(requests[0].content) == {
        "model": model.id,
        "messages": [{"role": "user", "content": "hello"}],
        "tools": [{"type": "function", "function": definition.model_dump()}],
        "stream": True,
        "enable_thinking": False,
        "stream_options": {"include_usage": True},
        "temperature": 0,
        "max_completion_tokens": 4,
        "tool_choice": "auto",
    }

    responses.append(Body([chunk({"content": "ok"}, "stop")]))
    results = [
        ToolResultMessage(
            tool_call_id=b.id, tool_name=b.name, content=[TextBlock(text="ok")]
        )
        for b in (first, second)
    ]
    reply = await client.complete(
        model, ModelContext(messages=[*context.messages, msg, *results])
    )
    assert reply.content == [TextBlock(text="ok")] and reply.usage is None
    assert len(requests) == 2
    wire = json.loads(requests[1].content)
    assert [m["tool_call_id"] for m in wire["messages"][-2:]] == ["id-1", "id-2"]
    assert "tools" not in wire and "max_tokens" not in wire
    assert clients[1].max_retries == 2 and clients[1].timeout == 120


@pytest.mark.parametrize(
    ("raw", "parsed"),
    [("{bad", None), ("[]", None), ("{}", {}), ('{"a":[1e400]}', None)],
)
async def test_argument_parsing(harness, raw, parsed):
    client, _, responses, _ = harness
    responses.append(Body([chunk(tool(0, raw, "f", "i"), "tool_calls")]))
    call = (await client.complete(model, context)).content[0]
    assert (
        isinstance(call, ToolCallBlock)
        and call.arguments == parsed
        and call.raw_arguments == raw
    )


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("stop", "stop"),
        ("length", "length"),
        ("content_filter", "content_filter"),
        ("other", "unknown"),
    ],
)
async def test_finish_reason(harness, reason, expected):
    client, _, responses, _ = harness
    responses.append(Body([chunk(reason=reason)]))
    assert (await client.complete(model, context)).stop_reason == expected


@pytest.mark.parametrize(
    ("chunks", "error"),
    [
        ([chunk({"content": "partial"})], ModelStreamError),
        (
            [chunk({"content": "partial"}), httpx.ReadError("synthetic-key")],
            ModelStreamError,
        ),
        ([chunk(tool(0, "{}", "f"), "tool_calls")], ModelProtocolError),
        ([chunk(tool(0, "{}", id="i"), "tool_calls")], ModelProtocolError),
        ([chunk({"reasoning_content": "reasoning"})], ModelProtocolError),
        ([{**chunk(), "choices": [{"index": 0}]}], ModelProtocolError),
        (
            [chunk({"tool_calls": [{"function": {"name": "missing_index"}}]})],
            ModelProtocolError,
        ),
        ([b"data: {broken\n\n"], ModelProtocolError),
        (
            [
                chunk(tool(0, "{}", "f", "i")),
                chunk(tool(1, "{}", "g", "i"), "tool_calls"),
            ],
            ModelProtocolError,
        ),
    ],
)
async def test_failed_stream(harness, chunks, error):
    client, requests, responses, clients = harness
    body = Body(chunks)
    responses.append(body)
    events = []
    with pytest.raises(error) as err:
        async for event in client.stream(model, context):
            events.append(event)
    assert not any(isinstance(e, StreamDoneEvent) for e in events)
    assert len(requests) == 1 and body.closed and clients[0].is_closed()
    assert "synthetic-key" not in str(err.value)


@pytest.mark.parametrize(
    "failure",
    [401, 500, httpx.ConnectError("synthetic-key"), httpx.ReadTimeout("synthetic-key")],
)
async def test_request_error(harness, failure, caplog):
    client, requests, responses, clients = harness
    responses.append(failure)
    with pytest.raises(ModelRequestError) as err:
        await client.complete(model, context, RequestOptions(max_retries=0))
    assert "synthetic-key" not in str(err.value) and "synthetic-key" not in caplog.text
    assert len(requests) == 1 and clients[0].is_closed()


async def test_close_and_cancel(harness):
    client, requests, responses, clients = harness
    body = Body([], wait=True)
    responses.append(body)
    async with aclosing(client.stream(model, context)) as events:
        assert isinstance(await anext(events), StreamStartEvent)
    assert body.closed and clients[-1].is_closed()
    waiting = Body([], wait=True)
    responses.append(waiting)
    events = client.stream(model, context)
    assert isinstance(await anext(events), StreamStartEvent)
    task = asyncio.create_task(anext(events))
    await asyncio.wait_for(waiting.waiting.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert waiting.closed and clients[-1].is_closed() and len(requests) == 2
    assert [e async for e in events] == []


async def test_local_errors_before_io(harness, monkeypatch):
    client, requests, _, _ = harness
    with pytest.raises(ModelProtocolError):
        await client.complete(
            model.model_copy(update={"max_output_tokens": 1}),
            context,
            RequestOptions(max_tokens=2),
        )
    definition = ToolDefinition(name="f", description="", parameters={"type": "object"})
    with pytest.raises(ModelProtocolError):
        await client.complete(
            model.model_copy(update={"supports_tools": False}),
            ModelContext(messages=[], tools=[definition]),
        )
    monkeypatch.delenv("HARNESS_TEST_KEY")
    with pytest.raises(CredentialError):
        await client.complete(model, context)
    assert requests == []


async def test_complete_requires_final_message(harness, monkeypatch):
    client, *_ = harness

    async def incomplete(*args):
        yield StreamStartEvent(message_id="unit")

    monkeypatch.setattr(client, "stream", incomplete)
    with pytest.raises(ModelStreamError):
        await client.complete(model, context)


@pytest.mark.parametrize("script", ["basic_chat", "stream_chat", "tool_call"])
async def test_example_with_simulated_service(
    harness, tmp_path, monkeypatch, capsys, script
):
    _, requests, responses, _ = harness
    path = tmp_path / "config.toml"
    path.write_text(
        '[defaults]\nmodel="demo"\n[providers.test]\nbase_url="https://unit.invalid/v1"\n'
        'api_key_env="HARNESS_TEST_KEY"\napi_protocol="openai-completions"\n'
        '[models.demo]\nid="wire-model"\nprovider="test"\n'
    )
    monkeypatch.setenv("HARNESS_CONFIG", str(path))
    monkeypatch.delenv("HARNESS_MODEL", raising=False)
    if script == "tool_call":
        responses.append(
            Body(
                [
                    chunk(
                        tool(0, '{"a":123,"b":456}', "multiply", "call-id"),
                        "tool_calls",
                    )
                ]
            )
        )
    responses.append(Body([chunk({"content": "56088"}, "stop")]))
    example = Path(__file__).resolve().parents[1] / "examples" / f"{script}.py"
    main = runpy.run_path(str(example))["main"]
    assert not requests
    await main()
    assert "56088" in capsys.readouterr().out
    assert len(requests) == (2 if script == "tool_call" else 1)
    if script == "tool_call":
        result = json.loads(requests[-1].content)["messages"][-1]
        assert result == {"role": "tool", "tool_call_id": "call-id", "content": "56088"}
