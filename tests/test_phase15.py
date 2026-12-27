"""Exercise all three official SDK transports without network or real keys."""

import asyncio
import json
import sys

import httpx
import pytest

from agent_harness.agent import Agent, AgentConfig
from agent_harness.agent.loop import _total_usage
from agent_harness.config import AppConfig, load_config
from agent_harness.core.messages import (
    SystemMessage,
    TextBlock,
    ToolResultMessage,
    Usage,
    message_adapter,
)
from agent_harness.llm.adapters.anthropic_messages import build_request
from agent_harness.llm.adapters.openai_completions import _request
from agent_harness.llm.adapters.openai_responses import request_for
from agent_harness.llm.client import ModelClient
from agent_harness.llm.errors import (
    ModelAccessError,
    ModelCompatibilityError,
    ModelProtocolError,
    ModelRequestError,
    ModelStreamError,
)
from agent_harness.llm.functions import bind_functions, observe_functions
from agent_harness.llm.types import (
    ContextPolicy,
    ModelConfig,
    ModelContext,
    NamedFunction,
    ProviderConfig,
    RequestOptions,
    RequiredChoice,
)
from agent_harness.session import AgentSession, SessionManager
from agent_harness.tools import ToolContext, ToolExecutor, ToolRegistry, tool
from tests.test_effective_history import user
from tests.test_model_config import TOML
from tests.test_model_stream import Body, chunk
from tests.test_model_stream import tool as chat_call
from tests.test_openai_responses import call, reasoning, terminal


def configuration():
    profiles = {
        "a": "anthropic-messages",
        "c": "openai-completions",
        "r": "openai-responses",
    }
    return AppConfig(
        providers={
            k: ProviderConfig(
                id=k,
                api_protocol=v,
                api_key_env="UNIT_" + k,
                base_url=f"https://{k}.invalid/base",
            )
            for k, v in profiles.items()
        },
        models={k: ModelConfig(id="unit", provider=k) for k in profiles},
    )


def test_optional_sdk_and_legacy(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text(TOML.replace("openai-completions", "anthropic-messages"))
    cfg = load_config(path)
    monkeypatch.setitem(sys.modules, "anthropic", None)
    with pytest.raises(ModelCompatibilityError, match="agent-harness"):
        ModelClient(cfg).preflight(cfg.select_model(), None, has_tools=False)
    cfg = configuration()
    ModelClient(cfg).preflight(cfg.models["c"], None, has_tools=True)
    old = message_adapter.validate_json(
        '{"role":"assistant","content":[],"usage":{"input_tokens":8,"output_tokens":5}}'
    )
    total = _total_usage(
        [old.usage, Usage(input_tokens=3, output_tokens=2, reasoning_tokens=1)]
    )
    assert total == Usage(input_tokens=11, output_tokens=7)
    assert _total_usage([old.usage, None]) == Usage()


@pytest.fixture
def wire(monkeypatch):
    cfg = configuration()
    for k in cfg.providers:
        monkeypatch.setenv("UNIT_" + k, "mock-" + k)
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "foreign")
    monkeypatch.delenv("ANTHROPIC_CUSTOM_HEADERS", raising=False)
    sent = []
    queue = []

    async def handle(request):
        headers = request.headers
        k = request.url.host[0]
        if k == "a":
            assert headers["x-api-key"] == "mock-a" and "authorization" not in headers
            assert request.url.path == "/base/v1/messages"
        else:
            assert (
                headers["authorization"] == "Bearer mock-" + k
                and "x-api-key" not in headers
            )
        sent.append(json.loads(request.content))
        body = queue.pop(0)
        if isinstance(body, Exception):
            raise body
        if isinstance(body, int):
            return httpx.Response(body, json={"error": {"message": "secret-marker"}})
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=body
        )

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(
        httpx.AsyncClient, "_transport_for_url", lambda self, url: transport
    )
    return ModelClient(cfg), queue, sent


def events(blocks, stop="end_turn"):
    result = [
        dict(
            type="message_start",
            message=dict(
                id="msg",
                type="message",
                role="assistant",
                model="unit",
                content=[],
                stop_reason=None,
                usage=dict(
                    input_tokens=3,
                    cache_read_input_tokens=11,
                    cache_creation_input_tokens=7,
                    output_tokens=1,
                ),
            ),
        )
    ]
    for i, (b, *ds) in enumerate(blocks):
        result.append(dict(type="content_block_start", index=i, content_block=b))
        result.extend(dict(type="content_block_delta", index=i, delta=d) for d in ds)
        result.append(dict(type="content_block_stop", index=i))
    return result + [
        dict(
            type="message_delta",
            delta=dict(stop_reason=stop, stop_sequence=None),
            usage=dict(output_tokens=8),
        ),
        dict(type="message_stop"),
    ]


def sse(seq, wait=False):
    return Body(
        [
            (
                f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode()
                if isinstance(e, dict)
                else e
            )
            for e in seq
        ],
        wait=wait,
    )


def text(value="done"):
    return [dict(type="text", text=""), dict(type="text_delta", text=value)]


def use(id="t1", raw='{"n":4}', name="twice"):
    return [
        dict(type="tool_use", id=id, name=name, input={}),
        *[dict(type="input_json_delta", partial_json=s) for s in [raw[:3], raw[3:]]],
    ]


think = [
    dict(type="thinking", thinking=""),
    dict(type="thinking_delta", thinking="PRIVATE"),
    dict(type="signature_delta", signature="sig"),
    dict(type="signature_delta", signature="nature"),
]
redacted = [dict(type="redacted_thinking", data="OPAQUE")]


@tool
def twice(n: int) -> int:
    """Double n."""
    return n * 2


def start(tmp_path, client, alias="a", session_id=None):
    registry = ToolRegistry()
    registry.register(twice)
    agent = Agent(
        AgentConfig(
            model=client.config.models[alias],
            context=ContextPolicy(keep_recent_tokens=1),
            request_options=RequestOptions(max_retries=0),
        ),
        client,
        ToolExecutor(),
        registry.select(["twice"]),
        ToolContext(tmp_path),
    )
    return AgentSession(
        agent,
        SessionManager(tmp_path / "home", tmp_path, session_id=session_id),
        client.config.select_model,
        alias,
    )


@pytest.mark.asyncio
async def test_messages_agent_multiple_tools(wire, tmp_path):
    pytest.importorskip("anthropic")
    client, q, sent = wire
    q.extend(
        [
            sse(
                events(
                    [think, redacted, text("progress"), use(), use("t2", "{}")],
                    "tool_use",
                )
            ),
            sse(events([text()])),
        ]
    )
    s = start(tmp_path, client)
    try:
        result = await s.agent.run("test")
        assert (
            result.completed
            and result.final_text == "done"
            and result.tool_call_count == 2
        )
        assert (
            result.http_requests == result.model_call_count == 2
            and result.summary_http_requests == 0
        )
        assert (
            result.main_usage
            == result.usage
            == Usage(
                input_tokens=42,
                output_tokens=16,
                cached_input_tokens=22,
                cache_creation_input_tokens=14,
            )
        )
        blocks = sent[-1]["messages"][-2]["content"]
        assert blocks[0] == dict(
            type="thinking", thinking="PRIVATE", signature="signature"
        )
        assert blocks[1] == redacted[0]
        assert sent[0]["tools"][0]["input_schema"] == twice.definition.parameters
        results = sent[-1]["messages"][-1]
        assert results["role"] == "user"
        assert [(b["tool_use_id"], b["is_error"]) for b in results["content"]] == [
            ("t1", False),
            ("t2", True),
        ]
        assert results["content"][0]["content"] == "8"
        assert "PRIVATE" not in repr(result)
    finally:
        s.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "seq,exc",
    [
        (events([text()])[:-1], ModelStreamError),
        (events([think[:-2], use()], "tool_use"), ModelProtocolError),
        (events([use(), use()], "tool_use"), ModelProtocolError),
        (events([use(raw="{")], "tool_use"), ModelProtocolError),
        (events([use(raw='{"a":1,"a":2}')], "tool_use"), ModelProtocolError),
        (events([use(raw="[1]")], "tool_use"), ModelProtocolError),
        (events([use()], "end_turn"), ModelProtocolError),
        (events([text()], "pause_turn"), ModelProtocolError),
        (
            events(
                [[dict(type="server_tool_use", name="web_search", input={}, id="srv")]],
                "tool_use",
            ),
            ModelProtocolError,
        ),
        (events([text()]) + [dict(type="message_stop")], ModelProtocolError),
        (events([text()])[1:], ModelProtocolError),
        ([httpx.ReadTimeout("secret-marker")], ModelStreamError),
        (
            [
                dict(
                    type="error",
                    error={"type": "overloaded_error", "message": "secret-marker"},
                )
            ],
            ModelStreamError,
        ),
    ],
)
async def test_malformed_and_close(wire, seq, exc):
    pytest.importorskip("anthropic")
    client, q, _ = wire
    body = sse(seq)
    q.append(body)
    with pytest.raises(exc) as error:
        await client.complete(
            client.config.models["a"], ModelContext(messages=[user("u")])
        )
    assert "secret-marker" not in str(error.value) and body.closed


@pytest.mark.asyncio
async def test_cancel_and_http(wire):
    pytest.importorskip("anthropic")
    client, q, sent = wire
    body = sse(events([use()], "tool_use")[:-2], True)
    q.extend([401, httpx.ConnectTimeout("secret-marker"), body])

    async def request():
        return await client.complete(
            client.config.models["a"],
            ModelContext(messages=[user("u")]),
            RequestOptions(max_retries=0),
        )

    for exc in (ModelAccessError, ModelRequestError):
        with pytest.raises(exc) as error:
            await request()
        assert "secret-marker" not in str(error.value)
    task = asyncio.create_task(request())
    await asyncio.wait_for(body.waiting.wait(), 3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert body.closed and len(sent) == 3


@pytest.mark.parametrize(
    "choice,kind",
    [
        (NamedFunction(name="twice"), "tool"),
        (RequiredChoice(type="required"), "any"),
        ("none", "none"),
        ("auto", "auto"),
    ],
)
def test_messages_functions(choice, kind):
    cfg = configuration()
    ctx = ModelContext(
        messages=[SystemMessage(content=[TextBlock(text="system")]), user("u")],
        memory_reference="ref",
        tools=[twice.definition],
    )
    req, _, _ = build_request(
        cfg.models["a"],
        cfg.providers["a"],
        ctx,
        RequestOptions(tool_choice=choice, max_tokens=500),
    )
    assert (
        req["system"] == [{"type": "text", "text": "system"}]
        and req["messages"][0]["content"][0]["text"] == "ref"
    )
    assert req["tool_choice"]["type"] == kind and req["max_tokens"] == 500
    seen = []
    with observe_functions(lambda tools, names: seen.append(names), choice):
        bind_functions(req, messages=True)
    assert seen == [() if choice == "none" else ("twice",)]


@pytest.mark.asyncio
async def test_resume_fork_switch_all_protocols_and_compact(wire, tmp_path):
    pytest.importorskip("anthropic")
    client, q, sent = wire
    q.extend([sse(events([think, use()], "tool_use")), sse(events([text()]))])
    s = start(tmp_path, client)
    try:
        assert (await s.agent.run("long " * 250)).completed
        sid = s.manager.id
    finally:
        s.close()
    s = start(tmp_path, client, session_id=sid)
    try:
        s.command("/fork", "")
        assert s.manager.id != sid
        q.append(sse(events([text()])))
        assert (await s.agent.run("continue")).completed
        assert "signature" in str(sent[-1])
        s.change_model("c")
        q.extend(
            [
                Body(
                    [
                        chunk({"reasoning_content": "CHAT_PRIVATE"}),
                        chunk(chat_call(0, '{"n":4}', "twice", "tc"), "tool_calls"),
                    ]
                ),
                Body([chunk({"content": "8"}, "stop")]),
            ]
        )
        result = await s.agent.run("again")
        assert result.completed and result.tool_call_count == 1
        assert (
            "PRIVATE" not in str(sent[-2])
            and sent[-1]["messages"][-2]["reasoning_content"] == "CHAT_PRIVATE"
        )
        s.change_model("r")
        q.extend(
            [
                Body(
                    [
                        terminal(
                            [
                                reasoning,
                                call(9) | dict(name="twice", arguments='{"n":5}'),
                            ]
                        )
                    ]
                ),
                Body(
                    [
                        terminal(
                            [
                                dict(
                                    type="message",
                                    role="assistant",
                                    content=[dict(type="output_text", text="10")],
                                )
                            ]
                        )
                    ]
                ),
            ]
        )
        result = await s.agent.run("again")
        assert result.completed and result.tool_call_count == 1
        assert "PRIVATE" not in str(sent[-1]) and reasoning in sent[-1]["input"]
        s.change_model("a")
        q.extend([sse(events([use("post")], "tool_use")), sse(events([text()]))])
        assert (await s.agent.run("again")).completed
        assert "CHAT_PRIVATE" not in str(sent[-1]) and "opaque-test-data" not in str(
            sent[-1]
        )
        q.append(sse(events([text("short")])))
        await s.agent.compact()
        assert (
            "tools" not in sent[-1]
            and "PRIVATE" not in str(sent[-1])
            and "opaque-test-data" not in str(sent[-1])
        )
        s.change_model("c")
        q.append(Body([chunk({"content": "ok"}, "stop")]))
        assert (
            await s.agent.run("after summary")
        ).completed and "Historical summary" in str(sent[-1])
        assert not q
    finally:
        s.close()


@pytest.mark.asyncio
async def test_chat_required_integrity_and_usage(wire):
    client, q, sent = wire
    cfg = client.config
    model = cfg.models["c"].model_copy(
        update=dict(thinking="enabled", reasoning_replay="required")
    )
    p = cfg.providers["c"]
    p.chat_thinking_field = "thinking"
    ctx = ModelContext(messages=[user("test")], tools=[twice.definition])
    usage = dict(
        prompt_tokens=20,
        completion_tokens=8,
        prompt_cache_hit_tokens=3,
        completion_tokens_details={"reasoning_tokens": 4},
    )
    q.append(
        Body(
            [
                chunk({"reasoning_content": "one"}),
                chunk({"reasoning_content": "two"}),
                chunk(chat_call(0, '{"n":2}', "twice", "tc"), "tool_calls")
                | {"usage": usage},
            ]
        )
    )
    msg = await client.complete(model, ctx)
    assert msg.usage == Usage(
        input_tokens=20, output_tokens=8, cached_input_tokens=3, reasoning_tokens=4
    )
    assert sent[0]["thinking"] == {"type": "enabled"}
    msg = message_adapter.validate_json(msg.model_dump_json())
    ctx.messages.extend(
        [
            msg,
            ToolResultMessage(
                tool_call_id="tc", tool_name="twice", content=[TextBlock(text="4")]
            ),
        ]
    )

    def request(m=model, profile=p):
        return _request(m, profile, ctx, RequestOptions())

    assert request()["messages"][1]["reasoning_content"] == "onetwo"
    for field in (dict(id="other"), dict(base_url="https://new.invalid")):
        assert "onetwo" not in str(request(cfg.models["c"], p.model_copy(update=field)))
    assert "onetwo" not in str(
        request(cfg.models["c"].model_copy(update={"id": "next"}))
    )
    original = msg.provider_data
    msg.provider_data = None
    with pytest.raises(ModelCompatibilityError):
        await client.complete(model, ctx)
    msg.provider_data = original
    msg.provider_data.items[0]["text"] = "mutated"
    with pytest.raises(ModelCompatibilityError):
        request()
    assert "mutated" not in str(request(cfg.models["c"]))
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_messages_integrity_and_unsigned_profile(wire):
    pytest.importorskip("anthropic")
    client, q, sent = wire
    model = client.config.models["a"].model_copy(
        update=dict(
            thinking="enabled", thinking_budget=1024, reasoning_replay="required"
        )
    )
    p = client.config.providers["a"]
    p.signed_thinking = False
    ctx = ModelContext(messages=[user("u")])
    q.append(sse(events([think[:2], use()], "tool_use")))
    msg = await client.complete(model, ctx)
    assert sent[0]["thinking"] == {"type": "enabled", "budget_tokens": 1024}
    ctx.messages.extend(
        [
            msg,
            ToolResultMessage(
                tool_call_id="t1", tool_name="twice", content=[TextBlock(text="8")]
            ),
        ]
    )
    assert "PRIVATE" in str(build_request(model, p, ctx, RequestOptions()))
    p.signed_thinking = True
    with pytest.raises(ModelCompatibilityError):
        build_request(model, p, ctx, RequestOptions())
    ctx.messages[0] = user("changed")
    with pytest.raises(ModelCompatibilityError):
        build_request(model, p, ctx, RequestOptions())
    assert "PRIVATE" not in str(
        build_request(client.config.models["a"], p, ctx, RequestOptions())
    )


@pytest.mark.asyncio
async def test_responses_encrypted_and_usage(wire):
    client, q, sent = wire
    model = client.config.models["r"].model_copy(
        update={"reasoning_effort": "low", "reasoning_replay": "required"}
    )
    ctx = ModelContext(messages=[user("u")])
    done = terminal([reasoning, call(1)])
    done["response"]["usage"].update(
        input_tokens_details={"cached_tokens": 2},
        output_tokens_details={"reasoning_tokens": 3},
    )
    q.append(Body([done]))
    msg = await client.complete(model, ctx)
    assert msg.usage == Usage(
        input_tokens=9, output_tokens=4, cached_input_tokens=2, reasoning_tokens=3
    )
    assert sent[0]["reasoning"] == {"effort": "low"}
    q.append(Body([terminal([call(2)])]))
    with pytest.raises(ModelCompatibilityError):
        await client.complete(model, ctx)
    q.append(
        Body(
            [
                dict(
                    type="response.output_item.added",
                    output_index=0,
                    item=reasoning | {"id": "other"},
                ),
                done,
            ]
        )
    )
    with pytest.raises(ModelProtocolError):
        await client.complete(model, ctx)
    ctx.messages.extend(
        [
            msg,
            ToolResultMessage(
                tool_call_id="call1", tool_name="f", content=[TextBlock(text="ok")]
            ),
        ]
    )
    msg.provider_data.items[0]["encrypted_content"] = "changed"
    with pytest.raises(ModelCompatibilityError):
        request_for(model, client.config.providers["r"], ctx, RequestOptions())


@pytest.mark.asyncio
async def test_auxiliary_request(wire):
    pytest.importorskip("anthropic")
    from agent_harness.memory.config import ExtractionConfig
    from agent_harness.memory.extraction import ExtractionStats, MemoryExtractor

    client, q, sent = wire
    stats = ExtractionStats()
    ext = MemoryExtractor(
        client,
        client.config.models["a"],
        ExtractionConfig(enabled=True, model="a"),
        stats,
        lambda: None,
    )
    q.append(sse(events([think, text('{"candidates":[]}')])))
    result = await ext.request({"id": "sample"})
    assert not result.candidates and stats.extraction_calls == stats.http_requests == 1
    assert (
        stats.cached_input_tokens == 11
        and stats.input_tokens == 21
        and "tools" not in sent[0]
    )


@pytest.mark.parametrize(
    "alias,fields,opts",
    [
        ("a", {"thinking": "enabled", "thinking_budget": 1024}, {"max_tokens": 1024}),
        ("a", {"thinking": "adaptive"}, {"tool_choice": "required"}),
        ("a", {"thinking": "adaptive", "supports_reasoning": False}, {}),
        ("c", {"supports_tool_choice": False}, {"tool_choice": "auto"}),
        ("r", {"thinking": "enabled"}, {}),
        ("c", {"thinking": "adaptive"}, {}),
        ("c", {"disable_thinking": True, "thinking": "enabled"}, {}),
    ],
)
def test_bad_combinations(alias, fields, opts):
    if opts.get("tool_choice") == "required":
        opts = {"tool_choice": RequiredChoice(type="required")}
    cfg = configuration()
    with pytest.raises(ModelCompatibilityError):
        ModelClient(cfg).preflight(
            cfg.models[alias].model_copy(update=fields),
            RequestOptions(**opts),
            has_tools=True,
        )


@pytest.mark.asyncio
async def test_live_harness_offline(wire, tmp_path, capsys, monkeypatch):
    from agent_harness.memory.config import MemoryConfig
    from agent_harness.memory.manager import MemoryManager
    from examples.verify_protocols_live import attach, check, profiles

    monkeypatch.delenv("DASHSCOPE_BASE_URL", raising=False)
    with pytest.raises(ValueError):
        profiles({"DASHSCOPE_BASE_URL": "https://not-allowed.invalid"}, "both")
    cfg = profiles(
        {
            "DASHSCOPE_BASE_URL": "https://ws-example.cn-beijing.maas.aliyuncs.com/apps/anthropic"
        },
        "both",
    )
    assert len(cfg.models) == 5
    client, q, _ = wire
    memory = MemoryManager(
        workspace=tmp_path,
        config=MemoryConfig(enabled=True, storage_path=tmp_path / "memory.db"),
    )
    session = attach(client, tmp_path, memory, "c")
    try:
        q.extend(
            [
                Body([chunk({"content": "OK-91"}, "stop")]),
                Body([chunk({"content": "private"})], wait=True),
            ]
        )
        assert await check(session, "text", "test", "OK-91")
        assert await asyncio.wait_for(check(session, "cancel", "test"), 4)
        assert "private" not in capsys.readouterr().out.replace("private_items", "")
    finally:
        session.close()
        memory.close()


@pytest.mark.asyncio
async def test_messages_http_retry_and_rejection(wire, tmp_path, monkeypatch):
    pytest.importorskip("anthropic")
    client, q, sent = wire
    from agent_harness.llm.accounting import count_http

    attempts = []
    model = client.config.models["a"]
    q.extend([500, sse(events([text()]))])
    with count_http(lambda: attempts.append(1)):
        await client.complete(
            model, ModelContext(messages=[user("u")]), RequestOptions(max_retries=1)
        )
    assert len(attempts) == 2
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "X-Foreign: private")
    with pytest.raises(ModelRequestError):
        await client.complete(model, ModelContext(messages=[user("u")]))
    assert len(sent) == 2


def test_required_chat_history_checks_non_tool_turns():
    from agent_harness.core.messages import AssistantMessage

    cfg = configuration()
    ctx = ModelContext(
        messages=[
            user("u"),
            AssistantMessage(content=[TextBlock(text="v")]),
            user("w"),
        ],
        tools=[twice.definition],
    )
    strict = cfg.models["c"].model_copy(update={"reasoning_replay": "required"})
    with pytest.raises(ModelCompatibilityError):
        _request(strict, cfg.providers["c"], ctx, RequestOptions())
    ctx.tools.clear()
    assert (
        len(_request(strict, cfg.providers["c"], ctx, RequestOptions())["messages"])
        == 3
    )


def test_example_matrix():
    from pathlib import Path

    cfg = load_config(Path(__file__).resolve().parents[1] / "examples/providers.toml")
    assert len(cfg.models) == 9
    from agent_harness.llm.client import validate_options

    for model in cfg.models.values():
        validate_options(
            model,
            cfg.request_options,
            has_tools=True,
            provider=cfg.providers[model.provider],
        )


@pytest.mark.asyncio
async def test_messages_discovery_and_cli_switch(wire):
    pytest.importorskip("anthropic")
    from agent_harness.cli.dispatch import Dispatch
    from tests.test_exposure_wire import agent
    from tests.test_tool_exposure import SEARCH, results

    client, q, sent = wire
    cfg = client.config
    a = agent(client, cfg.models["c"])
    d = Dispatch(a, "c", cfg.models, cfg.select_model)
    d.execute("/model", "a")
    q.extend(
        [
            sse(
                events(
                    [
                        use("s", '{"query":"multiply"}', SEARCH),
                        use("early", '{"a":2,"b":3}', "multiply"),
                    ],
                    "tool_use",
                )
            ),
            sse(events([use("ok", '{"a":2,"b":3}', "multiply")], "tool_use")),
            sse(events([text()])),
            sse(events([text()])),
        ]
    )
    r = await a.run("multiply")
    assert (
        r.completed
        and results(r)[1].message.is_error
        and results(r)[2].message.content[0].text == "6"
    )
    assert (await a.run("next")).completed
    assert [[t["name"] for t in req["tools"]] for req in sent] == [
        [SEARCH],
        [SEARCH, "multiply"],
        [SEARCH, "multiply"],
        [SEARCH],
    ]
    cfg.models["strict"] = cfg.models["c"].model_copy(
        update={"reasoning_replay": "required"}
    )
    with pytest.raises(ModelCompatibilityError):
        d.execute("/model", "strict")
    assert d.alias == "a"


def test_reordered_results_preserve_ids():
    from agent_harness.core.messages import AssistantMessage, ToolCallBlock

    cfg = configuration()
    calls = [ToolCallBlock(id=i, name="twice", arguments={"n": 3}) for i in ("x", "y")]
    ctx = ModelContext(
        messages=[
            user("u"),
            AssistantMessage(content=calls),
            *[
                ToolResultMessage(
                    tool_call_id=i, tool_name="twice", content=[TextBlock(text=i)]
                )
                for i in ("y", "x")
            ],
        ]
    )
    req, _, _ = build_request(
        cfg.models["a"], cfg.providers["a"], ctx, RequestOptions()
    )
    assert [
        (b["tool_use_id"], b["content"]) for b in req["messages"][-1]["content"]
    ] == [("x", "x"), ("y", "y")]
    assert ctx.messages[-1].tool_call_id == "x"
    ctx.messages.pop()
    with pytest.raises(ModelProtocolError):
        build_request(cfg.models["a"], cfg.providers["a"], ctx, RequestOptions())


@pytest.mark.asyncio
async def test_no_server_dispatched_tool_or_partial_commit(wire, tmp_path):
    pytest.importorskip("anthropic")
    client, q, _ = wire
    indirect = use()
    indirect[0]["caller"] = {"type": "code_execution_20250825", "tool_id": "srv"}
    q.extend(
        [sse(events([indirect], "tool_use")), sse(events([use()], "tool_use")[:-1])]
    )
    s = start(tmp_path, client)
    try:
        for reason in ["protocol_error", "model_error"]:
            r = await s.agent.run("test")
            assert (
                r.stop_reason == reason
                and not r.tool_call_count
                and len(r.new_messages) == 1
            )
            assert not s.agent.requires_recovery
    finally:
        s.close()
