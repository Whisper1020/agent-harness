"""Deterministic mock benchmark. No network and no model token accounting."""

import asyncio
import json
import statistics
from pathlib import Path
from time import perf_counter

from agent_harness.agent import Agent, AgentConfig
from agent_harness.agent.management import estimate, estimate_message
from agent_harness.agent.progress import ToolCallEnd, ToolCallStart
from agent_harness.llm.functions import function_fields
from agent_harness.llm.types import ModelConfig
from agent_harness.tools import Tool, ToolContext, ToolExecutor, ToolRegistry

from .run_demo import CalculatorModel, multiply


def catalog(count):
    registry = ToolRegistry()
    registry.register(multiply)

    def lookup(**kwargs):
        return "synthetic record"

    for i in range(1, count):
        fields = {"key": {"type": "string", "description": "Item identifier"}}
        fields.update(
            {
                f"filter_{k}": {
                    "type": "string",
                    "description": "Optional inventory filter",
                }
                for k in range(i % 5)
            }
        )
        registry.register(
            Tool.from_schema(
                name=f"inventory_get_{i:04d}",
                description=f"Read item {i} from the example inventory. "
                + "Include details. " * (i % 4),
                parameters={
                    "type": "object",
                    "properties": fields,
                    "required": ["key"],
                    "additionalProperties": False,
                },
                handler=lookup,
            )
        )
    return registry


def selection(registry, mode):
    return registry.select(
        registry.list_names(), exposure=dict.fromkeys(registry.list_names(), mode)
    )


async def sample(active):
    client = CalculatorModel()
    config = AgentConfig(model=ModelConfig(id="script", provider="local"))
    agent = Agent(config, client, ToolExecutor(), active, ToolContext(Path.cwd()))
    times = []

    def observe(e):
        if (
            isinstance(e, (ToolCallStart, ToolCallEnd))
            and e.tool_name == "search_tools"
        ):
            times.append(perf_counter())

    start = perf_counter()
    result = await agent.run(
        "请使用可用的计算工具计算 123 × 456。", on_progress=observe
    )
    duration = perf_counter() - start
    assert result.completed and result.final_text == "56088"

    def size(ctx):
        fields = function_fields(ctx.tools, None, responses=False)
        return len(
            json.dumps(
                fields["tools"], separators=(",", ":"), ensure_ascii=False
            ).encode()
        )

    costs = [
        estimate(ctx, config.model, None, config.context) for ctx in client.contexts
    ]
    first, loaded = client.contexts[:2]
    matches = []
    search_tokens = 0
    if times:
        assert len(times) == 2
        msg = loaded.messages[-1]
        search_tokens = estimate_message(msg)
        matches = json.loads(msg.content[0].text)["scheduled_tools"]
        assert [m["name"] for m in matches] == ["multiply"]
    return dict(
        initial=len(first.tools),
        bytes=size(first),
        tool_tokens=costs[0].tools,
        loaded_bytes=size(loaded),
        loaded_tokens=costs[1].tools,
        input_tokens=sum(c.total for c in costs),
        calls=result.model_call_count,
        search_result_tokens=search_tokens,
        search_ms=(times[1] - times[0]) * 1000 if times else None,
        total_ms=duration * 1000,
    )


async def main():
    for n in (100, 500, 1000):
        registry = catalog(n)
        for mode in ("direct", "deferred"):
            active = selection(registry, mode)
            await sample(active)
            rows = [await sample(active) for _ in range(3)]
            row = rows[0]
            for key in ("search_ms", "total_ms"):
                if row[key] is not None:
                    row[key] = round(statistics.median(x[key] for x in rows), 3)
            print(json.dumps(dict(count=n, mode=mode, **row)), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
