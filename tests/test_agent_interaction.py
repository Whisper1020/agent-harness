import asyncio
from collections import Counter

import pytest

from agent_harness.agent import AgentEvent, AgentProgress
from agent_harness.agent.progress import (
    MessageCommitted,
    ModelProgress,
    RunEnd,
    RunStart,
    ToolCallStart,
    TurnEnd,
)
from agent_harness.core.messages import AssistantMessage, Usage, UserMessage
from agent_harness.llm.errors import ModelRequestError
from agent_harness.llm.events import StreamStartEvent
from agent_harness.tools import tool
from tests.test_agent_lifecycle import make_agent
from tests.test_agent_runtime import batch, call, reply, setup

pytestmark = pytest.mark.asyncio


async def test_subscription_snapshot_lifetime_and_isolation():
    assert AgentEvent is AgentProgress
    agent, _ = setup([reply(), reply()])
    other, _ = setup([reply()])
    order = []
    late = []
    snapshots = []

    def listener(event):
        order.append(("persistent", type(event)))
        if isinstance(event, MessageCommitted):
            event.message.content.clear()
            raise ValueError("observer")

    def single(event):
        order.append(("single", type(event)))
        if isinstance(event, RunStart):
            unsubscribe()
            unsubscribe()
            agent.subscribe(late.append)

    unsubscribe = agent.subscribe(listener)
    agent.subscribe(listener)

    def audit(event):
        if isinstance(event, MessageCommitted) and isinstance(
            event.message, UserMessage
        ):
            snapshots.append(
                (
                    event.message.content[0].text,
                    agent.state.messages[-1].id == event.message.id,
                )
            )
        if isinstance(event, RunEnd):
            snapshots.append(
                (agent.state.last_result == event.result, agent.state.is_running)
            )

    agent.subscribe(audit)
    await agent.run("first", on_progress=single)
    assert order[:3] == [
        ("single", RunStart),
        ("persistent", RunStart),
        ("persistent", RunStart),
    ]
    assert order[3:5] == [
        ("single", MessageCommitted),
        ("persistent", MessageCommitted),
    ]
    assert not any(isinstance(e, RunStart) for e in late)
    agent.reset()
    size = len(order)
    await other.run("isolated")
    assert len(order) == size
    await agent.run("second")
    assert sum(isinstance(e, RunStart) for e in late) == 1
    assert snapshots == [
        ("first", True),
        (True, False),
        ("second", True),
        (True, False),
    ]


async def test_queues_in_real_model_contexts():
    usage = Usage(input_tokens=2, output_tokens=1)
    agent, client = setup(
        [batch(call(), call("2"), usage=usage), *[reply(usage=usage) for _ in range(4)]]
    )
    ids = []

    def control(e):
        if isinstance(e, RunStart):
            ids.append(agent.steer("early"))
            ids.extend([agent.follow_up("follow1"), agent.follow_up("follow2")])
        if isinstance(e, ModelProgress) and len(ids) == 3:
            ids.append(agent.steer("model"))
        if isinstance(e, ToolCallStart) and e.tool_call_id == "1":
            ids.append(agent.steer("tool"))
        if isinstance(e, TurnEnd) and e.turn_index == 2:
            ids.append(agent.steer("at end"))

    result = await agent.run("start", on_progress=control)
    seen = [
        [m.content[0].text for m in ctx.messages if isinstance(m, UserMessage)]
        for ctx in client.contexts
    ]
    assert seen == [
        ["start", "early"],
        ["start", "early", "model", "tool"],
        ["start", "early", "model", "tool", "at end"],
        ["start", "early", "model", "tool", "at end", "follow1"],
        ["start", "early", "model", "tool", "at end", "follow1", "follow2"],
    ]
    assert [m.role for m in client.contexts[1].messages] == [
        "user",
        "user",
        "assistant",
        "tool",
        "tool",
        "user",
        "user",
    ]
    assert result.completed and result.turn_count == result.model_call_count == 5
    assert result.tool_call_count == 2 and result.usage == Usage(
        input_tokens=10, output_tokens=5
    )
    assert sorted(
        m.id for m in result.new_messages[1:] if isinstance(m, UserMessage)
    ) == sorted(ids)


@pytest.mark.parametrize(
    "mode", ["max_turns", "model_error", "cancelled", "length", "tool_timeout"]
)
async def test_unconsumed_inputs_and_recovery(mode):
    @tool
    async def stall() -> int:
        """Wait until cancelled."""
        await asyncio.Event().wait()
        return 0

    step = {
        "max_turns": reply(),
        "model_error": ModelRequestError("offline"),
        "length": reply(reason="length"),
        "cancelled": batch(call()),
        "tool_timeout": batch(call(name="stall", args={})),
    }[mode]
    agent, client = setup([step, reply()], turns=1, tools=(stall,), timeout=0.01)
    ids = []
    rejected = []

    def control(e):
        if isinstance(e, RunStart):
            ids.append(agent.follow_up("later"))
        if isinstance(e, ModelProgress) and len(ids) == 1:
            ids.append(agent.steer("change"))
        if (
            isinstance(e, MessageCommitted)
            and isinstance(e.message, AssistantMessage)
            and mode == "cancelled"
        ):
            agent.cancel()
        if isinstance(e, RunEnd) or (
            isinstance(e, TurnEnd)
            and mode in {"tool_timeout", "model_error", "length", "cancelled"}
        ):
            try:
                agent.follow_up("too late")
            except RuntimeError:
                rejected.append(type(e))

    if mode == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await agent.run("go", on_progress=control)
    else:
        await agent.run("go", on_progress=control)
    result = agent.state.last_result
    assert result.stop_reason == mode and result.final_message is None
    assert [m.id for m in result.pending_follow_up + result.pending_steering] == ids
    assert not set(ids).intersection(m.id for m in result.new_messages)
    assert rejected == ([RunEnd] if mode == "max_turns" else [TurnEnd, RunEnd])
    assert agent.state.requires_recovery == (mode in {"cancelled", "tool_timeout"})
    agent.recover_interrupted_run(acknowledge_uncertain_execution=True)
    assert (await agent.run("next")).completed
    assert not set(ids).intersection(m.id for m in client.contexts[-1].messages)


async def test_cancel_between_input_commits():
    agent, client = setup([reply()])
    ids = []

    def control(e):
        if isinstance(e, RunStart):
            ids.extend([agent.steer("first"), agent.steer("second")])
            agent.state.pending_steering[0].content.clear()
        elif isinstance(e, MessageCommitted) and e.message.id in ids:
            agent.steer("third")
            agent.cancel()

    with pytest.raises(asyncio.CancelledError):
        await agent.run("start", on_progress=control)
    result = agent.state.last_result
    assert not client.contexts and result.new_messages[-1].id == ids[0]
    assert [m.content[0].text for m in result.pending_steering] == ["second", "third"]
    assert result.pending_steering[0].id == ids[1]


async def test_external_input_during_tool():
    entered, release = asyncio.Event(), asyncio.Event()

    @tool
    async def delayed() -> int:
        """Return after release."""
        entered.set()
        await release.wait()
        return 1

    agent, client = setup(
        [batch(call(name="delayed", args={})), reply()], tools=(delayed,)
    )
    with pytest.raises(RuntimeError, match="run"):
        agent.follow_up("idle")
    task = asyncio.create_task(agent.run("start"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        with pytest.raises(ValueError):
            agent.steer("  ")
        token = agent.steer("change")
        assert agent.state.pending_steering[0].id == token
        assert agent.state.messages[-1].role == "assistant"
    finally:
        release.set()
    assert (await task).completed and client.contexts[-1].messages[-1].id == token


@pytest.mark.parametrize("boundary", [MessageCommitted, TurnEnd])
@pytest.mark.parametrize("budget", [1, 2])
async def test_input_at_natural_stop(boundary, budget):
    agent, client = setup([reply(), reply()], turns=budget)
    accepted = []

    def control(event):
        if not isinstance(event, boundary) or event.turn_index != 1:
            return
        if isinstance(event, MessageCommitted) and not isinstance(
            event.message, AssistantMessage
        ):
            return
        accepted.append(agent.follow_up("one more"))

    agent.subscribe(control)
    result = await agent.run("first")
    assert len(accepted) == 1
    if budget == 1:
        assert result.stop_reason == "max_turns" and result.final_message is None
        assert [m.id for m in result.pending_follow_up] == accepted
        assert len(client.contexts) == 1
    else:
        assert result.completed and not result.pending_follow_up
        assert client.contexts[1].messages[-1].id == accepted[0]


async def test_protocol_failure_closes_input_before_stream_cleanup():
    cleaning, release = asyncio.Event(), asyncio.Event()

    async def stream(*args):
        try:
            yield StreamStartEvent(message_id="first")
            yield StreamStartEvent(message_id="duplicate")
        finally:
            cleaning.set()
            await release.wait()

    agent = make_agent(stream)
    task = asyncio.create_task(agent.run("start"))
    try:
        await asyncio.wait_for(cleaning.wait(), 2)
        assert agent.state.is_running
        assert not agent.cancel()
        with pytest.raises(RuntimeError, match="not accepting"):
            agent.steer("too late")
    finally:
        release.set()
    assert (await task).stop_reason == "protocol_error"


async def test_native_listener_cancellation_keeps_queued_input():
    agent, client = setup([])

    def stop(event):
        if isinstance(event, RunStart):
            agent.follow_up("later")
            raise asyncio.CancelledError

    agent.subscribe(stop)
    with pytest.raises(asyncio.CancelledError):
        await agent.run("start")
    assert not client.contexts and not agent.state.is_running
    assert agent.state.last_result.pending_follow_up[0].content[0].text == "later"


async def test_steering_arrives_before_first_follow_up_commit():
    agent, client = setup([reply(), reply(), reply()])
    follow_id = None
    observed = []

    def steer():
        observed.append(
            ([m.id for m in agent.state.pending_follow_up], agent.steer("S"))
        )

    def listen(event):
        nonlocal follow_id
        if isinstance(event, RunStart):
            follow_id = agent.follow_up("F")
        if isinstance(event, TurnEnd) and event.turn_index == 1:
            loop = asyncio.get_running_loop()
            # Deliver S at the checkpoint immediately preceding the first commit.
            loop.call_soon(loop.call_soon, steer)

    result = await agent.run("start", on_progress=listen)
    [(waiting, steer_id)] = observed
    assert waiting == [follow_id]
    requests = [
        [m.id for m in ctx.messages if isinstance(m, UserMessage)][1:]
        for ctx in client.contexts
    ]
    assert requests == [[], [steer_id], [steer_id, follow_id]]
    assert result.completed


@pytest.mark.parametrize(
    "step,reason",
    [
        (ModelRequestError("offline"), "model_error"),
        (reply(reason="length"), "length"),
        (batch(call()), "max_turns"),
        (reply(), "max_turns"),
    ],
)
async def test_terminal_turn_rejects_control(step, reason):
    agent, _ = setup([step], turns=1)
    observations = []

    def control(event):
        if isinstance(event, RunStart):
            agent.follow_up("pending")
        if isinstance(event, TurnEnd):
            try:
                agent.follow_up("too late")
            except RuntimeError:
                observations.append("closed")
            observations.append((event.reason, agent.cancel()))
        if isinstance(event, RunEnd):
            observations.append(event.result.stop_reason)

    result = await agent.run("start", on_progress=control)
    assert observations == ["closed", (reason, False), reason]
    assert result == agent.state.last_result and result.stop_reason == reason
    assert [m.content[0].text for m in result.pending_follow_up] == ["pending"]


@pytest.mark.parametrize("cancel_first", [False, True])
async def test_two_listeners_account_for_each_accepted_input(cancel_first):
    agent, _ = setup([batch(call())])
    accepted = []
    rejected = []
    cancellations = []

    def is_batch(event):
        return isinstance(event, MessageCommitted) and isinstance(
            event.message, AssistantMessage
        )

    def enqueue(event):
        if isinstance(event, RunStart):
            accepted.extend([agent.steer("early"), agent.follow_up("later")])
        if is_batch(event):
            for submit in (agent.steer, agent.follow_up):
                try:
                    accepted.append(submit("from listener"))
                except RuntimeError:
                    rejected.append(submit.__name__)

    def cancel(event):
        if is_batch(event):
            cancellations.append(agent.cancel())

    for listener in (cancel, enqueue) if cancel_first else (enqueue, cancel):
        agent.subscribe(listener)
    with pytest.raises(asyncio.CancelledError):
        await agent.run("start")
    result = agent.state.last_result
    assert cancellations == [True] and result.tool_call_count == 0
    assert rejected == (["steer", "follow_up"] if cancel_first else [])
    assert len(accepted) == (2 if cancel_first else 4)
    committed = [m.id for m in result.new_messages if isinstance(m, UserMessage)][1:]
    assert committed == accepted[:1]
    assert [m.id for m in result.pending_steering] == accepted[2:3]
    assert [m.id for m in result.pending_follow_up] == accepted[1::2]
    recorded = committed + [
        m.id for m in result.pending_steering + result.pending_follow_up
    ]
    assert Counter(recorded) == dict.fromkeys(accepted, 1)
