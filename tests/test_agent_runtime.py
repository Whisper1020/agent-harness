import asyncio
from pathlib import Path

import pytest
from pydantic import ValidationError

from agent_harness.agent import (
    Agent,
    AgentConfig,
    AgentContext,
    AgentToolResultMessage,
    CustomAgentMessage,
)
from agent_harness.agent.context import (
    agent_message_adapter,
    build_model_context,
    default_convert_to_llm,
)
from agent_harness.agent.errors import (
    AgentBusyError,
    AgentRecoveryError,
    AgentRecoveryRequiredError,
)
from agent_harness.agent.progress import (
    MessageCommitted,
    ModelProgress,
    RunEnd,
    RunStart,
    ToolCallStart,
    TurnEnd,
    TurnStart,
)
from agent_harness.core.messages import (
    AssistantMessage,
    TextBlock,
    ToolCallBlock,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from agent_harness.llm.errors import ModelRequestError
from agent_harness.llm.events import (
    StreamDoneEvent,
    StreamStartEvent,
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


def call(id="1", name="multiply", args=None):
    return ToolCallBlock(
        id=id, name=name, arguments={"a": 2, "b": 3} if args is None else args
    )


def reply(*blocks, reason="stop", usage=None):
    return AssistantMessage(content=list(blocks), stop_reason=reason, usage=usage)


def batch(*calls, usage=None):
    return reply(*calls, reason="tool_calls", usage=usage)


class Scripted:
    def __init__(self, steps):
        self.steps = list(steps)
        self.contexts = []
        self.closed = 0

    async def stream(self, model, context, options):
        self.contexts.append(context)
        step = self.steps.pop(0)
        try:
            if isinstance(step, Exception):
                raise step
            if isinstance(step, list):
                for event in step:
                    yield event
                return
            yield StreamStartEvent(message_id=step.id)
            yield StreamDoneEvent(message=step)
        finally:
            self.closed += 1


@tool
def multiply(a: int, b: int) -> int:
    return a * b


def setup(steps, *, tools=(multiply,), turns=5, timeout=None, executor=None, **kwargs):
    registry = ToolRegistry()
    for item in tools:
        registry.register(item)
    runner = Scripted(steps)
    config = AgentConfig(
        model=ModelConfig(id="unit", provider="test"),
        max_turns=turns,
        tool_timeout=timeout,
    )
    agent = Agent(
        config,
        runner,
        executor or ToolExecutor(),
        registry.select(registry.list_names()),
        ToolContext(Path.cwd()),
        **kwargs,
    )
    return agent, runner


@pytest.mark.asyncio
async def test_serial_runs_and_stats():
    usage = Usage(input_tokens=5, output_tokens=0)
    agent, client = setup(
        [
            batch(call(), call("2", args={"a": 1, "b": 8}), usage=usage),
            batch(call("3", args={"a": 6, "b": 7}), usage=Usage(input_tokens=2)),
            reply(TextBlock(text="42"), usage=usage),
            reply(),
        ],
        system_prompt="system",
    )
    events = []

    def observe(e):
        events.append(type(e).__name__)
        if isinstance(e, MessageCommitted):
            assert agent.state.messages[-1] == e.message
        if isinstance(e, RunEnd):
            assert not agent.state.is_running and agent.state.last_result == e.result

    result = await agent.run("compute", on_progress=observe)
    assert result.final_text == "42" and (
        result.turn_count,
        result.model_call_count,
        result.tool_call_count,
    ) == (3, 3, 3)
    assert result.usage == Usage(input_tokens=12)
    assert [x.content[0].text for x in client.contexts[1].messages[-2:]] == ["6", "8"]
    assert client.contexts[2].messages[-1].content[0].text == "42"
    assert all([t.name for t in ctx.tools] == ["multiply"] for ctx in client.contexts)
    assert events[:3] == ["RunStart", "MessageCommitted", "TurnStart"] and events[
        -2:
    ] == ["TurnEnd", "RunEnd"]
    assert events.count("ToolCallEnd") == 3 and client.closed == 3
    second = await agent.run("continue")
    assert second.final_text == "" and second.run_id != result.run_id
    assert tuple(agent.state.messages[1:]) == result.new_messages + second.new_messages
    result.new_messages[0].content.clear()
    assert agent.state.messages[1].content
    agent.state.messages.clear()
    agent.set_system_prompt("new")
    agent.reset()
    assert (
        len(agent.state.messages) == 1
        and agent.state.messages[0].content[0].text == "new"
        and agent.state.last_result is None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response,reason",
    [
        (reply(call(), reason="length"), "length"),
        (reply(reason="content_filter"), "content_filter"),
        (reply(reason="unknown"), "unknown"),
        (reply(call()), "protocol_error"),
        (batch(), "protocol_error"),
        (batch(call(), call()), "protocol_error"),
        (batch(call(name="bad name")), "protocol_error"),
        (batch(call(id=" ")), "protocol_error"),
        ([StreamStartEvent(message_id="a")], "protocol_error"),
        ([StreamDoneEvent(message=reply())], "protocol_error"),
        (ModelRequestError("private data"), "model_error"),
    ],
)
async def test_rejected_turn(response, reason):
    agent, client = setup([response])
    result = await agent.run("request")
    assert result.stop_reason == reason and result.final_message is None
    assert (
        len(result.new_messages) == 1
        and result.tool_call_count == 0
        and client.closed == 1
    )
    assert "private" not in (result.error_message or "")


@pytest.mark.asyncio
async def test_usage_missing_and_rejected():
    agent, _ = setup(
        [
            batch(call(), usage=Usage(input_tokens=0, output_tokens=4)),
            reply(reason="length", usage=Usage(input_tokens=3)),
            batch(call("2"), usage=Usage(input_tokens=1)),
            ModelRequestError("private"),
        ]
    )
    assert (await agent.run("one")).usage == Usage(input_tokens=3)
    result = await agent.run("two")
    assert result.usage == Usage() and result.stop_reason == "model_error"


@pytest.mark.asyncio
async def test_last_batch_and_repeated_id_across_turns():
    agent, client = setup([batch(call(), call("2")), batch(call())], turns=1)
    first = await agent.run("first")
    assert (
        first.stop_reason == "max_turns"
        and first.final_message is None
        and first.tool_call_count == 2
    )
    second = await agent.run("again")
    assert (
        second.stop_reason == "protocol_error"
        and second.tool_call_count == 0
        and len(client.contexts) == 2
    )


@pytest.mark.asyncio
async def test_tool_errors_are_messages():
    @tool
    def broken() -> int:
        raise ValueError("private")

    class Policy:
        async def check(self, req, args, ctx):
            return PermissionDecision(req.id != "4")

    raw = ToolCallBlock(id="5", name="multiply", arguments=None, raw_arguments="{")
    agent, client = setup(
        [
            batch(
                call(name="missing"),
                call("2", args={"x": 1}),
                call("3", "broken", {}),
                call("4"),
                raw,
            ),
            batch(call("6")),
            reply(),
        ],
        tools=(broken, multiply),
        executor=ToolExecutor(Policy()),
    )
    result = await agent.run("run")
    assert result.completed and result.tool_call_count == 6
    wrappers = [m for m in result.new_messages if isinstance(m, AgentToolResultMessage)]
    assert [m.details["error_code"] for m in wrappers[:-1]] == [
        "tool_not_available",
        "invalid_arguments",
        "execution_error",
        "permission_denied",
        "invalid_json_arguments",
    ]
    assert all(
        isinstance(m, ToolResultMessage) for m in client.contexts[1].messages[-5:]
    )
    assert wrappers[-1].message.content[0].text == "6"


@pytest.mark.asyncio
async def test_context_isolation_and_invalid_projection():
    details = {"a": [1]}
    msg = ToolResultMessage(tool_name="multiply", tool_call_id="1", content=[])
    wrapped = AgentToolResultMessage(message=msg, details=details)
    details["a"].clear()
    custom = CustomAgentMessage(custom_type="note", data={"private": 1})
    ctx = AgentContext([batch(call()), wrapped, custom], ToolRegistry().select([]))

    async def transform(messages):
        messages[1].details.clear()
        return messages

    projection = await build_model_context(ctx, transform)
    assert wrapped.details == {"a": [1]} and projection.messages == [
        ctx.messages[0],
        msg,
    ]
    assert (
        agent_message_adapter.validate_json(agent_message_adapter.dump_json(custom))
        == custom
    )
    with pytest.raises(ValueError):
        CustomAgentMessage(custom_type=" ", data={})
    with pytest.raises(ValueError):
        CustomAgentMessage(custom_type="x", data={"a": float("nan")})
    with pytest.raises(Exception):
        default_convert_to_llm([object()])

    async def orphan(messages):
        return [wrapped]

    agent, client = setup([], transform_context=orphan)
    result = await agent.run("request")
    assert (
        result.stop_reason == "context_error"
        and result.model_call_count == 0
        and client.contexts == []
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cancel_at",
    ["start", "turn", "delta", "batch", "tool_start", "between_calls", "between_turns"],
)
async def test_callback_cancel_checkpoints(cancel_at):
    msg = batch(call(), call("2"))
    steps = [
        [
            StreamStartEvent(message_id=msg.id),
            ToolCallDeltaEvent(
                content_index=0, tool_call_id="1", tool_name="mul", arguments_delta="{"
            ),
            StreamDoneEvent(message=msg),
        ]
    ]
    agent, client = setup(steps)
    seen = []

    def observe(e):
        seen.append(e)
        match cancel_at:
            case "start":
                trigger = isinstance(e, RunStart)
            case "turn":
                trigger = isinstance(e, TurnStart)
            case "delta":
                trigger = isinstance(e, ModelProgress) and isinstance(
                    e.event, ToolCallDeltaEvent
                )
            case "batch":
                trigger = isinstance(e, MessageCommitted) and isinstance(
                    e.message, AssistantMessage
                )
            case "tool_start":
                trigger = isinstance(e, ToolCallStart)
            case "between_calls":
                trigger = isinstance(e, MessageCommitted) and isinstance(
                    e.message, AgentToolResultMessage
                )
            case "between_turns":
                trigger = isinstance(e, TurnEnd)
        if trigger:
            assert agent.cancel()
            assert not agent.cancel()

    with pytest.raises(asyncio.CancelledError):
        await agent.run("cancel", on_progress=observe)
    assert isinstance(seen[-1], RunEnd) and not agent.cancel()
    state = agent.state
    assert (
        state.last_result.stop_reason == "cancelled"
        and not state.is_running
        and state.streaming_message is None
    )
    assert state.last_result.tool_call_count == {
        "between_calls": 1,
        "between_turns": 2,
    }.get(cancel_at, 0)
    if cancel_at in {"batch", "tool_start", "between_calls"}:
        assert state.interrupted_batch.uncertain_call_id is None
        agent.recover_interrupted_run()
        assert not agent.state.requires_recovery
        if cancel_at == "batch":
            assert state.interrupted_batch.unstarted_call_ids == ("1", "2")
            recovered = agent.state.messages[len(state.messages) :]
            assert [
                (item.message.tool_call_id, item.details["error_code"])
                for item in recovered
            ] == [("1", "not_executed"), ("2", "not_executed")]
    else:
        assert not state.requires_recovery
    assert client.closed == len(client.contexts)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_interrupted_recovery(cancel):
    entered = asyncio.Event()
    cleaned = asyncio.Event()

    @tool
    async def wait():
        entered.set()
        try:
            await asyncio.Future()
        finally:
            cleaned.set()

    agent, client = setup(
        [batch(call("a"), call("b", "wait", {}), call("c")), reply()],
        tools=(multiply, wait),
        timeout=None if cancel else 0.1,
    )
    task = asyncio.create_task(agent.run("batch"))
    await asyncio.wait_for(entered.wait(), 2)
    if cancel:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        assert (await task).stop_reason == "tool_timeout"
    state = agent.state
    assert cleaned.is_set() and state.requires_recovery and not state.is_running
    batch_record = state.interrupted_batch
    assert (batch_record.uncertain_call_id, batch_record.unstarted_call_ids) == (
        "b",
        ("c",),
    )
    assert state.last_result.tool_call_count == 2
    with pytest.raises(AgentRecoveryRequiredError):
        await agent.run("blocked")
    with pytest.raises(AgentRecoveryRequiredError):
        agent.reset()
    with pytest.raises(AgentRecoveryError):
        agent.recover_interrupted_run()
    assert state == agent.state
    agent.recover_interrupted_run(acknowledge_uncertain_execution=True)
    agent.recover_interrupted_run()
    assert state.last_result == agent.state.last_result
    newer = agent.state.messages[-2:]
    assert [m.details["error_code"] for m in newer] == [
        "execution_unknown",
        "not_executed",
    ]
    assert [m.message.tool_call_id for m in newer] == ["b", "c"] and all(
        m.message.is_error for m in newer
    )
    assert (await agent.run("resume")).completed and len(client.contexts) == 2


@pytest.mark.asyncio
async def test_busy_and_context_cancellation():
    entered = asyncio.Event()

    async def transform(messages):
        entered.set()
        await asyncio.Future()

    agent, client = setup([], transform_context=transform)
    task = asyncio.create_task(agent.run("first"))
    await asyncio.wait_for(entered.wait(), 2)
    with pytest.raises(AgentBusyError):
        await agent.run("blocked")
    for action in [
        agent.reset,
        lambda: agent.set_system_prompt("x"),
        lambda: agent.set_active_tools(None),
        lambda: agent.set_model(None),
        agent.recover_interrupted_run,
    ]:
        with pytest.raises(AgentBusyError):
            action()
    assert agent.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(agent.state.messages) == 1 and not client.contexts


@pytest.mark.parametrize(
    "opts",
    [
        {"max_turns": 0},
        {"max_turns": True},
        {"tool_timeout": float("nan")},
        {"tool_timeout": 0},
    ],
)
def test_config(opts):
    with pytest.raises(ValidationError):
        AgentConfig(model=ModelConfig(id="unit", provider="test"), **opts)


@pytest.mark.asyncio
async def test_response_ids_cannot_collide_with_projected_history():
    async def transform(messages):
        return [
            batch(call()),
            ToolResultMessage(tool_call_id="1", tool_name="multiply", content=[]),
            *messages,
        ]

    agent, _ = setup([batch(call())], transform_context=transform)
    result = await agent.run("request")
    assert result.stop_reason == "protocol_error"
    assert result.tool_call_count == 0 and len(result.new_messages) == 1


@pytest.mark.asyncio
async def test_custom_message_can_be_explicitly_projected():
    note = CustomAgentMessage(
        custom_type="note", data={"visible": "public", "private": "private"}
    )
    ctx = AgentContext([note], ToolRegistry().select([]))

    def convert(messages):
        return [UserMessage(content=[TextBlock(text=messages[0].data["visible"])])]

    projected = await build_model_context(ctx, convert_to_llm=convert)
    assert projected.messages[0].content[0].text == "public"
    assert "private" not in projected.model_dump_json()


@pytest.mark.asyncio
async def test_agent_owns_model_configuration():
    config = AgentConfig(model=ModelConfig(id="original", provider="unit"))
    observed = []

    class Client:
        async def stream(self, model, context, options):
            observed.append(model.id)
            message = reply()
            yield StreamStartEvent(message_id=message.id)
            yield StreamDoneEvent(message=message)

    agent = Agent(
        config,
        Client(),
        ToolExecutor(),
        ToolRegistry().select([]),
        ToolContext(Path.cwd()),
    )
    config.model.id = "external mutation"
    await agent.run("one")
    agent.set_model(ModelConfig(id="new", provider="unit"))
    await agent.run("two")
    assert observed == ["original", "new"]
