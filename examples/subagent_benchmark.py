"""Offline scheduling probe. Fixed delay, no network, no credentials."""

import asyncio
import json
from pathlib import Path
from statistics import median
from time import perf_counter

from agent_harness.agent import Agent, AgentConfig
from agent_harness.core.messages import AssistantMessage, TextBlock
from agent_harness.llm.events import StreamDoneEvent, StreamStartEvent
from agent_harness.llm.types import ModelConfig
from agent_harness.subagents import SubagentPolicy
from agent_harness.tools import ActiveToolSet, ToolContext, ToolExecutor


class Delay:
    def __init__(self):
        self.peak = self.active = 0

    async def stream(self, model, context, options):
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(0.15)
            msg = AssistantMessage(
                content=[TextBlock(text="ready")], stop_reason="stop"
            )
            yield StreamStartEvent(message_id=msg.id)
            yield StreamDoneEvent(message=msg)
        finally:
            self.active -= 1


async def trial(limit):
    client = Delay()
    parent = Agent(
        AgentConfig(model=ModelConfig(id="delay", provider="offline")),
        client,
        ToolExecutor(),
        ActiveToolSet([]),
        ToolContext(Path.cwd()),
        subagents=SubagentPolicy(enabled=True, max_concurrency=limit),
    )
    start = perf_counter()
    async with parent.delegation() as batch:
        for i in range(6):
            await batch.spawn(f"probe {i}")
        rows = await batch.wait_all()
        collected = perf_counter()
    end = perf_counter()
    tree = batch.summary()
    leaked = sum(t.get_name().startswith("subagent-") for t in asyncio.all_tasks())
    assert tree.peak == limit == client.peak and tree.calls == 6
    assert (
        not leaked and not client.active and all(v.status == "completed" for v in rows)
    )
    return dict(
        limit=limit,
        peak=client.peak,
        leaked=leaked,
        elapsed=end - start,
        cumulative=tree.cumulative_seconds,
        cleanup=end - collected,
        excess=end - start - 6 * 0.15 / limit,
        times=[
            dict(start=v.started - start, end=v.ended - start, queued=v.queue_seconds)
            for v in rows
        ],
    )


async def main():
    for limit in (1, 2, 3):
        runs = [await trial(limit) for _ in range(3)]
        print(
            json.dumps(
                dict(
                    limit=limit,
                    runs=runs,
                    medians={
                        k: median(r[k] for r in runs)
                        for k in ("elapsed", "cumulative", "cleanup", "excess")
                    },
                )
            )
        )


if __name__ == "__main__":
    asyncio.run(main())
