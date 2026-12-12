"""Three bounded live checks. Only summary statistics are printed."""

import asyncio
from unittest.mock import patch

from agent_harness.agent import AgentToolResultMessage
from agent_harness.agent.progress import (
    MessageCommitted,
    ModelProgress,
    RunEnd,
    RunStart,
    ToolCallEnd,
    ToolCallStart,
    TurnEnd,
    TurnStart,
)
from agent_harness.core.messages import AssistantMessage, UserMessage
from agent_harness.llm.client import ModelClient
from examples.agent_run import create_agent, multiply
from examples.verify_agent_live import mentions


async def check(case):
    agent = create_agent(multiply)
    events, mirror, requests = [], [], []
    input_id = None
    stream = ModelClient.stream

    def traced(client, model, context, options):
        requests.append([m.id for m in context.messages])
        return stream(client, model, context, options)

    def observe(event):
        nonlocal input_id
        events.append(event)
        if input_id is None and isinstance(event, ToolCallStart):
            if case == "steering":
                input_id = agent.steer(
                    "Change the next multiplier from 2 to 5. Use multiply with the first result and 5."
                )
            elif case == "follow_up":
                input_id = agent.follow_up(
                    "Now use multiply to multiply the preceding answer by 3."
                )

    agent.subscribe(observe)
    agent.subscribe(mirror.append)
    prompt = "Use multiply to calculate 12 times 7, then report the product."
    if case == "steering":
        prompt += " After receiving the first result, use multiply again to double it."
    with patch.object(ModelClient, "stream", traced):
        result = await agent.run(prompt)

    kinds = {type(e) for e in events}
    counts = (result.model_call_count, result.tool_call_count)
    common = (
        events == mirror
        and isinstance(events[0], RunStart)
        and isinstance(events[-1], RunEnd)
        and sum(isinstance(e, RunStart) for e in events) == 1
        and all(e.run_id == result.run_id for e in events)
        and {
            RunStart,
            TurnStart,
            ModelProgress,
            MessageCommitted,
            ToolCallStart,
            ToolCallEnd,
            TurnEnd,
            RunEnd,
        }
        == kinds
        and events[-1].result == result
        and result.completed
        and not result.pending_steering
        and not result.pending_follow_up
        and result.turn_count == len(requests) == result.model_call_count
    )
    history = result.new_messages
    outputs = [
        m.message.content[0].text
        for m in history
        if isinstance(m, AgentToolResultMessage) and not m.message.is_error
    ]
    boundary = True
    if case != "events":
        index = next(
            (
                i
                for i, m in enumerate(history)
                if isinstance(m, UserMessage) and m.id == input_id
            ),
            0,
        )
        previous = history[index - 1]
        first_request = 1 if case == "steering" else 2
        boundary = (
            index > 0
            and isinstance(
                previous,
                AgentToolResultMessage if case == "steering" else AssistantMessage,
            )
            and len(requests) > first_request
            and all(
                (input_id in ids) == (i >= first_request)
                for i, ids in enumerate(requests)
            )
        )
    expected = {
        "events": ["84"],
        "steering": ["84", "420"],
        "follow_up": ["84", "252"],
    }[case]
    behavior = outputs == expected and mentions(result, int(expected[-1]))
    print(
        case,
        result.stop_reason,
        "model/tool calls",
        counts,
        "events",
        len(events),
        "dispatch",
        common,
        "input boundary",
        boundary,
        "products",
        outputs,
        "answer verified",
        behavior,
        flush=True,
    )
    return common and boundary and behavior


async def main():
    outcomes = [await check(case) for case in ("events", "steering", "follow_up")]
    if not all(outcomes):
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
