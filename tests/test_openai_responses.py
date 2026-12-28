import asyncio
import json

import httpx
import pytest

from agent_harness.config import AppConfig
from agent_harness.core.messages import (
    TextBlock,
    ToolResultMessage,
    UserMessage,
    message_adapter,
)
from agent_harness.llm.adapters.openai_responses import request_for
from agent_harness.llm.client import ModelClient
from agent_harness.llm.errors import ModelProtocolError, ModelStreamError
from agent_harness.llm.types import (
    ModelConfig,
    ModelContext,
    ProviderConfig,
    RequestOptions,
)
from agent_harness.tools.builtins import Builtins
from tests.test_model_stream import Body

pytestmark = pytest.mark.asyncio
provider = ProviderConfig(
    id="p",
    api_protocol="openai-responses",
    base_url="https://unit.invalid/v1",
    api_key_env="UNIT_KEY",
)
model = ModelConfig(id="gpt-6.2-sol", provider="p")
user = UserMessage(content=[TextBlock(text="hello")])
reasoning = dict(
    type="reasoning", id="r1", summary=[], encrypted_content="opaque-test-data"
)


def call(n):
    return dict(
        type="function_call",
        id=f"item{n}",
        call_id=f"call{n}",
        name="f",
        arguments='{"x":1}',
        status="completed",
    )


def terminal(items, status="completed", reason=None):
    return {
        "type": "response." + status,
        "response": dict(
            model=model.id,
            status=status,
            output=items,
            usage=dict(input_tokens=9, output_tokens=4),
            incomplete_details=dict(reason=reason) if reason else None,
        ),
    }


@pytest.fixture
def service(monkeypatch):
    requests = []
    bodies = []

    async def handle(r):
        assert str(r.url) == "https://unit.invalid/v1/responses"
        requests.append(json.loads(r.content))
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=bodies.pop(0)
        )

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(
        httpx.AsyncClient, "_transport_for_url", lambda self, url: transport
    )
    monkeypatch.setenv("UNIT_KEY", "unit")
    return (
        ModelClient(AppConfig(providers={"p": provider}, models={"sol": model})),
        bodies,
        requests,
    )


async def test_replay(service, tmp_path):
    client, bodies, requests = service
    calls = [call(1), call(2)]
    events = []
    for n, item in enumerate(calls, 1):
        events.append(
            dict(type="response.output_item.added", output_index=n, item=item)
        )
        for fragment in ('{"x":', "1}"):
            events.append(
                dict(
                    type="response.function_call_arguments.delta",
                    output_index=n,
                    item_id=item["id"],
                    delta=fragment,
                )
            )
        events.append(dict(type="response.output_item.done", output_index=n, item=item))
    items = [reasoning, *calls]
    bodies.append(Body([*events, terminal(items)]))
    ctx = ModelContext(
        messages=[user], tools=Builtins(tmp_path).active().get_definitions()
    )
    stream = [
        e async for e in client.stream(model, ctx, RequestOptions(max_tokens=800))
    ]
    assert [e.content_index for e in stream if e.type == "tool_call_delta"] == [
        0,
        0,
        0,
        1,
        1,
        1,
    ]
    msg = message_adapter.validate_json(stream[-1].message.model_dump_json())
    assert msg.stop_reason == "tool_calls" and msg.usage.input_tokens == 9
    assert [b.id for b in msg.content] == ["call1", "call2"]
    first = requests[0]
    assert first["max_output_tokens"] == 800 and first["store"] is False
    assert first["include"] == ["reasoning.encrypted_content"]
    assert all(t["strict"] is False and "function" not in t for t in first["tools"])
    assert len(first["tools"]) == 4
    ctx.messages += [
        msg,
        *[
            ToolResultMessage(
                tool_name="f", tool_call_id=b.id, content=[TextBlock(text="ok")]
            )
            for b in msg.content
        ],
    ]

    def inputs(m=model):
        return request_for(m, provider, ctx, RequestOptions())["input"]

    assert inputs()[1:4] == items
    assert [i["call_id"] for i in inputs()[-2:]] == ["call1", "call2"]
    assert reasoning not in inputs(model.model_copy(update={"id": "different"}))
    # The runtime projection may lose its prefix while the stored original
    # still has all the provider data needed for a compatible replay.
    from tests.test_agent_runtime import setup

    agent, _ = setup([])
    agent.load_history(ctx.messages)
    agent._replace_effective_history([m.id for m in ctx.messages[1:]])
    effective = ModelContext(messages=agent.state.messages)
    assert (
        reasoning
        not in request_for(model, provider, effective, RequestOptions())["input"]
    )
    original = ModelContext(messages=agent.active_history())
    assert (
        request_for(model, provider, original, RequestOptions())["input"][1:4] == items
    )
    ctx.messages.pop(0)
    assert reasoning not in inputs()
    ctx.messages.insert(0, user)
    msg.content[0].arguments = {"x": 2}
    assert reasoning not in inputs() and json.loads(inputs()[1]["arguments"]) == {
        "x": 2
    }


@pytest.mark.parametrize(
    "reason,stop",
    [("max_output_tokens", "length"), ("content_filter", "content_filter")],
)
async def test_incomplete(service, reason, stop):
    client, bodies, _ = service
    bodies.append(Body([terminal([], "incomplete", reason)]))
    msg = await client.complete(model, ModelContext(messages=[user]))
    assert msg.stop_reason == stop and msg.provider_data is None


@pytest.mark.parametrize(
    "events,error",
    [
        ([], ModelStreamError),
        ([{"type": "response.failed"}], ModelStreamError),
        ([httpx.ReadError("closed")], ModelStreamError),
        ([terminal([dict(type="web_search_call", id="w")])], ModelProtocolError),
    ],
)
async def test_stream_failure(service, events, error):
    client, bodies, _ = service
    body = Body(events)
    bodies.append(body)
    with pytest.raises(error):
        await client.complete(model, ModelContext(messages=[user]))
    assert body.closed


async def test_cancel(service):
    client, bodies, _ = service
    body = Body([], wait=True)
    bodies.append(body)
    task = asyncio.create_task(client.complete(model, ModelContext(messages=[user])))
    await asyncio.wait_for(body.waiting.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert body.closed


async def test_segmented_text(service):
    client, bodies, _ = service
    item = dict(
        type="message",
        role="assistant",
        id="msg",
        status="completed",
        content=[dict(type="output_text", text="abc", annotations=[])],
    )
    bodies.append(
        Body(
            [
                *[
                    dict(
                        type="response.output_text.delta",
                        output_index=0,
                        content_index=0,
                        delta=x,
                    )
                    for x in ("a", "bc")
                ],
                terminal([item]),
            ]
        )
    )
    events = [e async for e in client.stream(model, ModelContext(messages=[user]))]
    assert [e.delta for e in events if e.type == "text_delta"] == ["a", "bc"]
    assert events[-1].message.content == [TextBlock(text="abc")]


async def test_official_chat_preflight(tmp_path):
    p = provider.model_copy(
        update={
            "api_protocol": "openai-completions",
            "base_url": "https://api.openai.com/v1",
        }
    )
    client = ModelClient(AppConfig(providers={"p": p}, models={"sol": model}))
    with pytest.raises(ModelProtocolError, match="openai-responses"):
        await client.complete(
            model,
            ModelContext(
                messages=[user], tools=Builtins(tmp_path).active().get_definitions()
            ),
        )


@pytest.mark.parametrize("raw", ["[]", "{", '{"x": NaN}'])
async def test_unparsed_function_arguments(service, raw):
    client, bodies, _ = service
    item = call(1)
    item["arguments"] = raw
    bodies.append(Body([terminal([item])]))
    msg = await client.complete(model, ModelContext(messages=[user]))
    assert msg.content[0].arguments is None and msg.content[0].raw_arguments == raw


async def test_timeout_closes_unfinished_response(service):
    client, bodies, _ = service
    body = Body([], wait=True)
    bodies.append(body)
    # Start the timeout only once the mock stream is open and blocked on a read.
    async with asyncio.timeout(10), asyncio.TaskGroup() as group:
        request = group.create_task(
            client.complete(model, ModelContext(messages=[user]))
        )
        await body.waiting.wait()
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0):
                await request
    assert request.cancelled() and body.closed


async def test_refusal_is_text(service):
    client, bodies, _ = service
    item = dict(
        type="message",
        role="assistant",
        id="ref",
        status="completed",
        content=[dict(type="refusal", refusal="Cannot comply.")],
    )
    bodies.append(Body([terminal([item])]))
    msg = await client.complete(model, ModelContext(messages=[user]))
    assert msg.stop_reason == "stop" and msg.content == [
        TextBlock(text="Cannot comply.")
    ]
