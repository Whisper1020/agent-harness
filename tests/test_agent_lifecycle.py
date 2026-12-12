import asyncio
import threading
from pathlib import Path

import pytest

from agent_harness.agent import Agent, AgentConfig
from agent_harness.agent.errors import AgentBusyError, AgentRecoveryError
from agent_harness.agent.progress import (
    MessageCommitted,
    ModelProgress,
    RunEnd,
    TurnEnd,
)
from agent_harness.agent.recovery import recovery_messages
from agent_harness.core.messages import AssistantMessage, TextBlock, ToolCallBlock
from agent_harness.llm.events import (
    StreamDoneEvent,
    StreamStartEvent,
    TextDeltaEvent,
    ToolCallDeltaEvent,
)
from agent_harness.llm.types import ModelConfig
from agent_harness.tools import (
    PermissionDecision,
    ToolContext,
    ToolExecutor,
    ToolRegistry,
    tool,
)
from agent_harness.tools.errors import ToolExecutionError

pytestmark = pytest.mark.asyncio


def make_agent(stream, *tools, executor=None):
    class Client:
        def stream(self, *args):
            return stream(*args)

    registry = ToolRegistry()
    for item in tools:
        registry.register(item)
    return Agent(
        AgentConfig(model=ModelConfig(id="test", provider="local"), max_turns=1),
        Client(),
        executor or ToolExecutor(),
        registry.select(registry.list_names()),
        ToolContext(Path.cwd()),
    )


async def test_live_draft_and_observer_isolation(caplog):
    @tool
    def run(x: int) -> int:
        return x

    call = ToolCallBlock(id="call", name="run", arguments={"x": 2})
    answer = AssistantMessage(
        content=[TextBlock(text="ab"), call], stop_reason="tool_calls"
    )

    async def stream(*args):
        yield StreamStartEvent(message_id=answer.id)
        for text in ["a", "b"]:
            yield TextDeltaEvent(content_index=0, delta=text)
        for args in ['{"x":', "2}"]:
            yield ToolCallDeltaEvent(
                content_index=1,
                tool_call_id="call",
                tool_name="run",
                arguments_delta=args,
            )
        yield StreamDoneEvent(message=answer)

    agent = make_agent(stream, run)
    drafts = []

    def observe(e):
        if isinstance(e, ModelProgress) and isinstance(e.event, ToolCallDeltaEvent):
            draft = agent.state.streaming_message
            drafts.append(draft)
            e.event.tool_name = "tampered"
        elif isinstance(e, MessageCommitted):
            e.message.model_copy()
            if isinstance(e.message, AssistantMessage):
                e.message.content.clear()
            raise RuntimeError("private callback text")

    result = await agent.run("run", on_progress=observe)
    assert drafts[-1].text_blocks == {0: "ab"}
    assert (
        drafts[-1].tool_calls[1].name == "run"
        and drafts[-1].tool_calls[1].raw_arguments == '{"x":2}'
    )
    assert result.new_messages[-1].message.content[0].text == "2"
    assert (
        "private callback text" not in caplog.text and "callback failed" in caplog.text
    )


async def test_model_cancel_releases_stream():
    entered = asyncio.Event()
    closed = asyncio.Event()

    async def stream(*args):
        try:
            yield StreamStartEvent(message_id="draft")
            entered.set()
            await asyncio.Future()
        finally:
            closed.set()

    agent = make_agent(stream)
    task = asyncio.create_task(agent.run("wait"))
    await asyncio.wait_for(entered.wait(), 2)
    assert agent.state.streaming_message.message_id == "draft"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    state = agent.state
    assert closed.is_set() and not state.is_running and state.streaming_message is None
    assert (
        len(state.messages) == 1
        and state.last_result.model_call_count == 1
        and state.last_result.usage is None
    )


@pytest.mark.parametrize("mode", ["thread", "permission", "internal"])
async def test_executor_boundary_interrupt(mode):
    entered = asyncio.Event()
    release = threading.Event()
    finished = asyncio.Event()
    loop = asyncio.get_running_loop()
    ran = []

    @tool
    def work():
        ran.append(True)
        loop.call_soon_threadsafe(entered.set)
        release.wait(5)
        loop.call_soon_threadsafe(finished.set)

    class Policy:
        async def check(self, *args):
            if mode == "internal":
                raise RuntimeError("private policy detail")
            if mode == "permission":
                entered.set()
                await asyncio.Future()
            return PermissionDecision(True)

    async def stream(*args):
        msg = AssistantMessage(
            content=[
                ToolCallBlock(id=k, name="work", arguments={})
                for k in ("first", "second")
            ],
            stop_reason="tool_calls",
        )
        yield StreamStartEvent(message_id=msg.id)
        yield StreamDoneEvent(message=msg)

    agent = make_agent(stream, work, executor=ToolExecutor(Policy()))
    task = asyncio.create_task(agent.run("work"))
    try:
        if mode == "internal":
            with pytest.raises(ToolExecutionError):
                await task
        else:
            await asyncio.wait_for(entered.wait(), 2)
            agent.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        state = agent.state
        assert state.last_result.stop_reason == (
            "internal_error" if mode == "internal" else "cancelled"
        )
        if mode == "thread":
            assert state.interrupted_batch.uncertain_call_id == "first"
            assert state.interrupted_batch.unstarted_call_ids == ("second",)
        else:
            assert state.interrupted_batch.uncertain_call_id is None
            assert state.interrupted_batch.unstarted_call_ids == ("first", "second")
        assert bool(ran) == (mode == "thread") and not finished.is_set()
        with pytest.raises(AgentRecoveryError):
            recovery_messages([], state.interrupted_batch, True)
        agent.set_system_prompt("new prompt")
        agent.recover_interrupted_run(acknowledge_uncertain_execution=True)
        assert (
            len(agent.state.messages) == 5
            and state.last_result == agent.state.last_result
        )
    finally:
        release.set()
        if ran:
            await asyncio.wait_for(finished.wait(), 2)


async def test_invalid_callback_rejected_before_start():
    async def stream(*args):
        pytest.fail()
        yield

    async def unsupported(event):
        pass

    agent = make_agent(stream)
    with pytest.raises(TypeError):
        await agent.run("hello", on_progress=unsupported)
    assert not agent.state.is_running and not agent.state.messages


@pytest.mark.parametrize("first", ["caller", "agent"])
async def test_repeated_cancellation_waits_for_async_cleanup(first):
    streaming = asyncio.Event()
    cleaning = asyncio.Event()
    release = asyncio.Event()
    cleaned = asyncio.Event()
    ends = []

    async def stream(*args):
        try:
            yield StreamStartEvent(message_id="draft")
            streaming.set()
            await asyncio.Future()
        finally:
            cleaning.set()
            await release.wait()
            cleaned.set()

    agent = make_agent(stream)

    def observe(event):
        if isinstance(event, RunEnd):
            ends.append(
                (cleaned.is_set(), agent.state.is_running, event.result.stop_reason)
            )

    waiter = asyncio.create_task(agent.run("hello", on_progress=observe))
    try:
        await asyncio.wait_for(streaming.wait(), 2)
        assert waiter.cancel() if first == "caller" else agent.cancel()
        await asyncio.wait_for(cleaning.wait(), 2)
        assert not agent.cancel()
        for _ in range(2):
            waiter.cancel()
            await asyncio.sleep(0)
        assert not waiter.done() and agent.state.is_running and not ends
        with pytest.raises(AgentBusyError):
            await agent.run("another")
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(waiter, 2)
    assert ends == [(True, False, "cancelled")]
    assert not agent.state.requires_recovery


@pytest.mark.parametrize("at", ["commit", "turn_end"])
@pytest.mark.parametrize("source", ["agent", "caller"])
async def test_final_commit_wins_over_late_cancellation(at, source):
    message = AssistantMessage(content=[TextBlock(text="done")], stop_reason="stop")

    async def stream(*args):
        yield StreamStartEvent(message_id=message.id)
        yield StreamDoneEvent(message=message)

    agent = make_agent(stream)
    reasons = []
    accepted = []

    def observe(event):
        if isinstance(event, TurnEnd):
            reasons.append(event.reason)
        if isinstance(event, RunEnd):
            reasons.append(event.result.stop_reason)
        if (
            at == "commit"
            and isinstance(event, MessageCommitted)
            and isinstance(event.message, AssistantMessage)
        ) or (at == "turn_end" and isinstance(event, TurnEnd)):
            accepted.append(agent.cancel())
            if source == "caller":
                waiter.cancel()

    waiter = asyncio.create_task(agent.run("hello", on_progress=observe))
    if source == "caller":
        with pytest.raises(asyncio.CancelledError):
            await waiter
    else:
        assert (await waiter).final_text == "done"
    assert accepted == [False] and reasons == ["completed", "completed"]
    state = agent.state
    assert state.last_result.final_message == state.messages[-1] == message
    assert state.last_result.completed and not state.requires_recovery


def generator_callback(event):
    yield event


async def async_generator_callback(event):
    yield event


class GeneratorObserver:
    def __call__(self, event):
        yield event


class AsyncGeneratorObserver:
    async def __call__(self, event):
        yield event


@pytest.mark.parametrize(
    "callback",
    [
        generator_callback,
        async_generator_callback,
        GeneratorObserver(),
        AsyncGeneratorObserver(),
    ],
)
async def test_generator_callback_rejected_before_run(callback):
    async def stream(*args):
        pytest.fail("invalid callback reached model")
        yield

    agent = make_agent(stream)
    before = agent.state
    with pytest.raises(TypeError, match="synchronous"):
        await agent.run("hello", on_progress=callback)
    assert before == agent.state


async def test_internal_loop_is_independently_callable():
    import agent_harness.agent as public_api
    from agent_harness.agent.context import AgentContext
    from agent_harness.agent.loop import _agent_loop, _Record

    assert not hasattr(public_api, "agent_loop")

    class Client:
        async def stream(self, *args):
            message = AssistantMessage(content=[], stop_reason="stop")
            yield StreamStartEvent(message_id=message.id)
            yield StreamDoneEvent(message=message)

    context = AgentContext([], ToolRegistry().select([]))
    config = AgentConfig(model=ModelConfig(id="test", provider="local"))
    result = await _agent_loop(
        context,
        config,
        Client(),
        ToolExecutor(),
        ToolContext(Path.cwd()),
        record=_Record("test"),
        emit=lambda _: None,
    )
    assert result.completed and result.final_message == context.messages[0]
