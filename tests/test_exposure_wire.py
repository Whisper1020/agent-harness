"""Exercise the actual OpenAI SDK request bodies over mock transports."""

import json
from pathlib import Path

import pytest

from agent_harness.agent import Agent, AgentConfig
from agent_harness.llm.adapters import openai_completions as chat
from agent_harness.tools import ActiveToolSet, ToolContext, ToolExecutor
from tests.test_agent_runtime import multiply
from tests.test_model_stream import Body, chunk, model, tool
from tests.test_model_stream import harness as harness
from tests.test_openai_responses import call, reasoning, terminal
from tests.test_openai_responses import model as sol
from tests.test_openai_responses import service as service
from tests.test_tool_exposure import DEFER, SEARCH, item, results

pytestmark = pytest.mark.asyncio


def agent(client, target, tools=(DEFER,)):
    return Agent(
        AgentConfig(model=target),
        client,
        ToolExecutor(),
        ActiveToolSet(tools),
        ToolContext(Path.cwd()),
    )


def completion(name, args, id):
    return Body([chunk(tool(0, json.dumps(args), name, id), "tool_calls")])


def done():
    return Body([chunk({"content": "6"}, "stop")])


async def test_serialized_chat(harness):
    client, requests, responses, _ = harness
    responses.extend(
        [
            completion(SEARCH, {"query": "multiply"}, "a"),
            completion("multiply", {"a": 2, "b": 3}, "b"),
            done(),
            done(),
        ]
    )
    a = agent(client, model)
    r = await a.run("multiply")
    assert r.completed and results(r)[1].message.content[0].text == "6"
    await a.run("again")
    sent = [json.loads(r.content) for r in requests]
    assert [[t["function"]["name"] for t in req["tools"]] for req in sent] == [
        [SEARCH],
        [SEARCH, "multiply"],
        [SEARCH, "multiply"],
        [SEARCH],
    ]
    assert [m["tool_call_id"] for m in sent[-1]["messages"] if m["role"] == "tool"] == [
        "a",
        "b",
    ]


async def test_serialized_responses(service):
    client, bodies, requests = service
    first = call(1) | dict(name=SEARCH, arguments='{"query":"multiply"}')
    second = call(2) | dict(name="multiply", arguments='{"a":2,"b":3}')
    text = dict(
        type="message",
        role="assistant",
        status="completed",
        id="ans",
        content=[dict(type="output_text", text="6", annotations=[])],
    )
    bodies.extend(
        Body([terminal(items)])
        for items in ([reasoning, first], [second], [text], [text])
    )
    a = agent(client, sol)
    r = await a.run("multiply")
    assert r.completed and results(r)[1].message.content[0].text == "6"
    assert (await a.run("again")).completed
    assert [[t["name"] for t in req["tools"]] for req in requests] == [
        [SEARCH],
        [SEARCH, "multiply"],
        [SEARCH, "multiply"],
        [SEARCH],
    ]
    history = requests[-1]["input"]
    assert reasoning in history and first in history and second in history
    assert [
        i["call_id"] for i in history if i.get("type") == "function_call_output"
    ] == ["call1", "call2"]


async def test_adapter_removal_narrows_dispatch(harness, monkeypatch):
    client, requests, responses, _ = harness
    original = chat._request

    def filter_request(*args):
        payload = original(*args)
        payload["tools"] = [
            x for x in payload["tools"] if x["function"]["name"] != "multiply"
        ]
        return payload

    monkeypatch.setattr(chat, "_request", filter_request)
    responses.extend([completion("multiply", {"a": 2, "b": 3}, "a"), done()])
    a = agent(client, model, [multiply, item("other").with_exposure("direct")])
    r = await a.run("test")
    assert len(json.loads(requests[0].content)["tools"]) == 1
    assert results(r)[0].details["error_code"] == "tool_not_available"
    assert a.exposure_status.request_count == 1
