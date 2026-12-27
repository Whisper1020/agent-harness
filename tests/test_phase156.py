"""Protocol closure checks using SDK streams, isolated sessions and local tools."""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from agent_harness.agent import Agent, AgentConfig
from agent_harness.agent.progress import PermissionRequested, RunEnd, RunStart
from agent_harness.core.messages import Usage
from agent_harness.llm.types import ContextPolicy, RequestOptions
from agent_harness.memory import ExtractionConfig
from agent_harness.memory.extraction import ExtractionStats, MemoryExtractor
from agent_harness.session import AgentSession, SessionManager
from agent_harness.tools import ActiveToolSet, ToolContext, ToolExecutor
from agent_harness.tools.approval import ApprovalBroker
from agent_harness.tools.builtins import Builtins
from examples.verify_protocols_live import attach, check
from tests.test_memory_extraction import FACT, automatic
from tests.test_model_stream import Body, chunk
from tests.test_model_stream import tool as chat_call
from tests.test_openai_responses import call, reasoning, terminal
from tests.test_phase15 import events, redacted, sse, start, text, think, twice, use
from tests.test_phase15 import wire as wire
from tests.test_tool_exposure import SEARCH

pytestmark = pytest.mark.asyncio


def messages(*blocks, stop="end_turn"):
    return sse(events(list(blocks), stop))


def session(
    root, client, *, policy=None, tools=(twice,), suite=None, memory=None, sid=None
):
    cfg = client.config
    agent = Agent(
        AgentConfig(
            model=cfg.models["a"],
            request_options=RequestOptions(max_retries=0),
            context=policy or ContextPolicy(),
        ),
        client,
        ToolExecutor(suite) if suite else ToolExecutor(),
        ActiveToolSet(list(tools)),
        ToolContext(root),
        memory_manager=memory,
        memory_tools=False,
    )
    return AgentSession(
        agent,
        SessionManager(root / "home", root, session_id=sid),
        cfg.select_model,
        "a",
    )


async def test_messages_mcp_discover_approve_deny_cancel_resume(
    tmp_path, wire, monkeypatch
):
    pytest.importorskip("anthropic")
    pytest.importorskip("mcp")
    from tests.test_mcp_integration import MARK, demo

    monkeypatch.chdir(tmp_path)
    client, q, sent = wire
    suite = Builtins(tmp_path, broker=ApprovalBroker(timeout=4))
    requests = []
    choices = iter([False, True, None])
    waiting = asyncio.Event()

    def approve(event):
        if isinstance(event, PermissionRequested):
            requests.append(event.request)
            choice = next(choices)
            if choice is None:
                waiting.set()
            else:
                assert suite.broker.resolve(event.request.id, choice)

    with TemporaryDirectory(prefix="harness-demo-") as directory:
        marker = Path(directory) / "calls.txt"
        async with demo(marker.parent) as manager:
            suite.mcp = manager
            target = next(t for t in manager.get_tools() if t.definition.name == MARK)
            tools = [target.with_exposure("deferred")]
            s = session(tmp_path, client, suite=suite, tools=tools)
            sid = s.manager.id
            s.agent.subscribe(approve)
            try:
                for index in range(3):
                    q.extend(
                        [
                            messages(
                                use(f"s{index}", '{"query":"mark"}', SEARCH),
                                stop="tool_use",
                            ),
                            messages(
                                think,
                                use(f"m{index}", '{"seconds":0}', MARK),
                                stop="tool_use",
                            ),
                        ]
                    )
                    if index == 2:
                        task = asyncio.create_task(s.agent.run("mark"))
                        try:
                            await asyncio.wait_for(waiting.wait(), 5)
                        finally:
                            s.agent.cancel()
                            with pytest.raises(asyncio.CancelledError):
                                await task
                        assert not suite.broker.pending
                        assert not suite.broker.resolve(requests[-1].id, True)
                        assert s.agent.interrupted_batch.unstarted_call_ids == ("m2",)
                        break
                    q.append(messages(text()))
                    result = await s.agent.run("mark")
                    assert result.completed and result.tool_call_count == 2
                    assert [t["name"] for t in sent[-3]["tools"]] == [SEARCH]
                    assert MARK in [t["name"] for t in sent[-2]["tools"]]
                    item = sent[-1]["messages"][-1]["content"][0]
                    assert item["tool_use_id"] == f"m{index}" and item["is_error"] == (
                        index == 0
                    )
                    assert marker.exists() == bool(index)
                assert len(requests) == 3 and all(
                    "MCP local" in req.operation for req in requests
                )
            finally:
                s.close()
            s = session(tmp_path, client, suite=suite, tools=tools, sid=sid)
            try:
                assert s.agent.requires_recovery
                s.agent.recover_interrupted_run()
                assert (
                    s.agent.state.messages[-1].details["error_code"] == "not_executed"
                )
                q.append(messages(text()))
                assert (await s.agent.run("continue")).completed
                recovery = sent[-1]["messages"][-2]["content"][0]
                assert recovery["tool_use_id"] == "m2" and recovery["is_error"]
                assert [t["name"] for t in sent[-1]["tools"]] == [SEARCH]
                assert len(marker.read_text().splitlines()) == 1
            finally:
                s.close()


async def test_messages_extraction_and_new_session_injection(wire, tmp_path):
    pytest.importorskip("anthropic")
    client, q, sent = wire
    with automatic(tmp_path, batch_size=1) as memory:
        s = session(tmp_path, client, memory=memory)

        def evidence(e):
            if isinstance(e, RunEnd):
                mid = e.result.new_messages[0].id
                data = dict(
                    candidates=[
                        dict(
                            type="semantic",
                            scope="project",
                            content=FACT,
                            evidence_ids=[mid],
                            reason="Explicit fact",
                        )
                    ]
                )
                q.append(messages(text(json.dumps(data))))

        s.agent.subscribe(evidence)
        try:
            q.append(messages(think, redacted, text("acknowledged")))
            r = await s.agent.run(FACT)
            assert r.completed and r.http_requests == 1 and r.usage.input_tokens == 21
            stats = await s.scheduler.wait_idle()
            assert stats.added == stats.http_requests == stats.extraction_calls == 1
            assert stats.input_tokens == 21 and stats.cache_creation_input_tokens == 7
            (record,) = memory.list_memories()
            assert record.sources[0].message_id == r.new_messages[0].id
            assert (
                len(sent) == 2
                and "tools" not in sent[1]
                and "PRIVATE" not in str(sent[1])
            )
            assert "OPAQUE" not in str(sent[1]) and len(s.agent.active_history()) == 2
        finally:
            await s.aclose()
        s = session(tmp_path, client, memory=memory)
        try:
            q.append(messages(text("answer")))
            assert (await s.agent.run("项目测试环境是什么？")).completed
            assert "HARNESS-7429" in str(sent[-1]["messages"][0])
            assert "HARNESS-7429" not in str(s.agent.active_history())
            memory.forget(record.id, expected_revision=record.revision)
            q.append(messages(text("unknown")))
            assert (await s.agent.run("same question?")).completed
            assert "HARNESS-7429" not in str(sent[-1])
        finally:
            await s.aclose()


async def test_messages_steering_follow_up_and_private_stream_cancel(wire, tmp_path):
    pytest.importorskip("anthropic")
    client, q, sent = wire
    s = start(tmp_path, client)
    try:
        body = sse(events([think, redacted, text("draft")])[:-2], wait=True)
        q.append(body)
        task = asyncio.create_task(s.agent.run("interrupt"))
        await asyncio.wait_for(body.waiting.wait(), 4)
        assert s.agent.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        r = s.agent.state.last_result
        assert (
            body.closed
            and r.usage is None
            and r.http_requests == r.model_call_count == 1
        )
        assert not s.agent.requires_recovery and len(r.new_messages) == 1

        def steer(e):
            if isinstance(e, RunStart):
                s.agent.steer("GUIDANCE")
                s.agent.follow_up("LATER")

        q.extend([messages(text("first")), messages(text("second"))])
        r = await s.agent.run("restart", on_progress=steer)
        assert r.completed and r.final_text == "second"
        assert "GUIDANCE" in str(sent[1]) and "LATER" not in str(sent[1])
        assert "LATER" in str(sent[2])
        assert not any(marker in str(sent) for marker in ("PRIVATE", "OPAQUE", "draft"))
    finally:
        s.close()


async def test_matrix_rejects_sequential_calls_for_multi(wire, tmp_path, capsys):
    client, q, _ = wire
    s = attach(client, tmp_path, None, "c")
    try:
        for sku in ("C", "D"):
            q.append(
                Body(
                    [
                        chunk(
                            chat_call(0, json.dumps({"sku": sku}), "inventory", sku),
                            "tool_calls",
                        )
                    ]
                )
            )
        q.append(Body([chunk({"content": "125"}, "stop")]))
        assert not await check(s, "multi", "two", "125", ("C", "D"))
        row = json.loads(capsys.readouterr().out)
        assert row["batches"] == [1, 1] and row["errors"] == 0
    finally:
        s.close()


def answer(alias):
    if alias == "c":
        return Body(
            [
                chunk({"content": "ok"}, "stop")
                | {
                    "usage": {
                        "prompt_tokens": 9,
                        "completion_tokens": 4,
                        "prompt_tokens_details": {"cached_tokens": 2},
                    }
                }
            ]
        )
    if alias == "r":
        final = terminal(
            [
                dict(
                    type="message",
                    role="assistant",
                    content=[dict(type="output_text", text="ok")],
                )
            ]
        )
        final["response"]["usage"]["input_tokens_details"] = {"cached_tokens": 2}
        return Body([final])
    return messages(text("ok"))


@pytest.mark.parametrize("alias", ["a", "c", "r"])
async def test_cancel_at_terminal_usage_without_committing_reply(wire, tmp_path, alias):
    from agent_harness.agent.progress import ModelProgress
    from agent_harness.llm.events import StreamDoneEvent

    if alias == "a":
        pytest.importorskip("anthropic")
    client, q, sent = wire
    s = start(tmp_path, client, alias)
    try:
        q.append(answer(alias))

        def cancel(event):
            if isinstance(event, ModelProgress) and isinstance(
                event.event, StreamDoneEvent
            ):
                s.agent.cancel()

        with pytest.raises(asyncio.CancelledError):
            await s.agent.run("late cancellation", on_progress=cancel)
        r = s.agent.state.last_result
        assert (
            r.stop_reason == "cancelled"
            and len(r.new_messages) == 1
            and not r.final_message
        )
        assert r.http_requests == r.model_call_count == len(sent) == 1
        expected = (
            Usage(
                input_tokens=21,
                output_tokens=8,
                cached_input_tokens=11,
                cache_creation_input_tokens=7,
            )
            if alias == "a"
            else Usage(input_tokens=9, output_tokens=4, cached_input_tokens=2)
        )
        assert r.main_usage == r.usage == expected
    finally:
        s.close()


@pytest.mark.parametrize("alias", ["a", "c", "r"])
async def test_failure_after_charged_tool_turn_marks_unknown(wire, tmp_path, alias):
    client, q, sent = wire
    if alias == "a":
        pytest.importorskip("anthropic")
        first = messages(think, use(), stop="tool_use")
    elif alias == "c":
        first = Body(
            [
                chunk(chat_call(0, '{"n":4}', "twice", "tc"), "tool_calls")
                | {"usage": {"prompt_tokens": 5, "completion_tokens": 3}}
            ]
        )
    else:
        first = Body(
            [terminal([reasoning, call(1) | dict(name="twice", arguments='{"n":4}')])]
        )
    s = start(tmp_path, client, alias)
    try:
        q.extend([first, 503])
        result = await s.agent.run("test")
        assert result.stop_reason == "model_error" and result.tool_call_count == 1
        assert (
            result.http_requests
            == result.model_call_count
            == result.model_attempt_count
            == len(sent)
            == 2
        )
        assert result.new_messages[1].usage.input_tokens > 0
        assert (
            result.main_usage == result.usage == Usage()
            and result.summary_usage is None
        )
        assert not s.agent.requires_recovery
    finally:
        s.close()


@pytest.mark.parametrize("failure", [False, True])
async def test_messages_automatic_compaction_private_prefix_and_accounting(
    wire, tmp_path, failure
):
    pytest.importorskip("anthropic")
    client, q, sent = wire
    model = client.config.models["a"]
    model.context_window = 6000
    policy = ContextPolicy(keep_recent_tokens=1, safety_margin=3700, summary_tokens=300)
    s = session(tmp_path, client, policy=policy)
    try:
        q.extend(
            [messages(think, redacted, use(), stop="tool_use"), messages(text("first"))]
        )
        assert (await s.agent.run("seed")).completed
        assert "PRIVATE" in str(sent[1])
        assert (await s.agent.context_usage()).total < 1550
        q.extend(
            [503 if failure else messages(text("handoff")), messages(text("answer"))]
        )
        r = await s.agent.run("next " + "task " * 850)
        assert r.completed and r.summary_calls == r.summary_http_requests == 1
        assert r.http_requests == r.model_call_count == 2 and len(sent) == 4
        assert r.main_usage == Usage(
            input_tokens=21,
            output_tokens=8,
            cached_input_tokens=11,
            cache_creation_input_tokens=7,
        )
        assert "tools" not in sent[2]
        assert not any(
            sensitive in str(sent[2])
            for sensitive in ("PRIVATE", "signature", "OPAQUE")
        )
        if failure:
            assert r.usage == Usage() and r.summary_usage is None
            assert not s.agent.last_compaction and "PRIVATE" in str(sent[-1])
        else:
            assert r.summary_usage == r.main_usage
            assert r.usage == Usage(
                input_tokens=42,
                output_tokens=16,
                cached_input_tokens=22,
                cache_creation_input_tokens=14,
            )
            assert s.agent.last_compaction.reason == "threshold"
            assert "handoff" in str(sent[-1]) and "PRIVATE" not in str(sent[-1])
    finally:
        s.close()


async def test_auxiliary_failure_and_missing_usage_are_not_free(wire):
    from agent_harness.llm.errors import ModelRequestError

    client, q, sent = wire
    stats = ExtractionStats()
    ext = MemoryExtractor(
        client,
        client.config.models["c"],
        ExtractionConfig(enabled=True),
        stats,
        lambda: None,
    )
    ok = chunk({"content": '{"candidates":[]}'}, "stop")
    measured = Body(
        [
            ok
            | {
                "usage": dict(
                    prompt_tokens=15, completion_tokens=6, prompt_cache_hit_tokens=2
                )
            }
        ]
    )
    q.extend([measured, 503, Body([ok])])
    await ext.request([])
    assert stats.cached_input_tokens == 2 and stats.missing_usage == 0
    with pytest.raises(ModelRequestError):
        await ext.request([], compare=True)
    assert stats.missing_usage == 1 and stats.cached_input_tokens is None
    await ext.request([])
    assert stats.extraction_calls == 2 and stats.consolidation_calls == 1
    assert stats.http_requests == len(sent) == 3 and stats.missing_usage == 2
    assert (stats.input_tokens, stats.output_tokens) == (15, 6)
    assert stats.cache_creation_input_tokens is None and stats.reasoning_tokens is None


async def test_chat_private_resume_and_compaction(wire, tmp_path):
    client, q, sent = wire
    s = start(tmp_path, client, "c")
    sid = s.manager.id
    try:
        q.extend(
            [
                Body(
                    [
                        chunk({"reasoning_content": "CHAT_SECRET"}),
                        chunk(chat_call(0, '{"n":4}', "twice", "tc"), "tool_calls"),
                    ]
                ),
                answer("c"),
            ]
        )
        assert (await s.agent.run("first " + "old " * 300)).completed
    finally:
        s.close()
    s = start(tmp_path, client, "c", sid)
    try:
        q.extend([answer("c"), answer("c"), answer("c")])
        assert (await s.agent.run("again")).completed
        assert sent[-1]["messages"][1]["reasoning_content"] == "CHAT_SECRET"
        await s.agent.compact()
        assert "CHAT_SECRET" not in str(sent[-1])
        assert (await s.agent.run("now")).completed
        assert "CHAT_SECRET" not in str(sent[-1]) and "Historical summary" in str(
            sent[-1]
        )
    finally:
        s.close()
