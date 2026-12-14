"""Offline model for the real Agent. Add --mcp to exercise the stdio server."""

import argparse
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_harness.agent import Agent, AgentConfig
from agent_harness.core.messages import AssistantMessage, TextBlock, ToolCallBlock
from agent_harness.llm.events import StreamDoneEvent, StreamStartEvent
from agent_harness.llm.types import ModelConfig
from agent_harness.tools import ToolContext, ToolExecutor, ToolRegistry, tool
from agent_harness.tools.builtins import Builtins


@tool
def current_unit():
    """Return the unit used for this calculation."""
    return "pieces"


@tool
def multiply(a: int, b: int):
    """Multiply two integers. Calculator for multiplication, products and arithmetic."""
    return a * b


@tool
def add(a: int, b: int):
    """Add two integers."""
    return a + b


@tool(exposure="hidden")
def hidden_multiply():
    return "private"


@tool
def disabled_multiply():
    return "disabled"


class CalculatorModel:
    """Scripted decisions, deriving the final answer from actual tool output."""

    def __init__(self, target="multiply"):
        self.target = target
        self.contexts = []

    async def stream(self, model, context, options):
        self.contexts.append(context)
        last = context.messages[-1]
        visible = {t.name for t in context.tools}
        if last.role == "tool":
            assert not last.is_error
        if last.role == "tool" and last.tool_name == self.target:
            value = json.loads(last.content[0].text)
            if isinstance(value, dict):
                value = value["result"]
            reply = AssistantMessage(
                content=[TextBlock(text=str(value))], stop_reason="stop"
            )
        else:
            if self.target not in visible:
                assert "search_tools" in visible and last.role == "user"
                block = ToolCallBlock(
                    id="search", name="search_tools", arguments={"query": "multiply"}
                )
            else:
                block = ToolCallBlock(
                    id="product", name=self.target, arguments={"a": 123, "b": 456}
                )
            reply = AssistantMessage(content=[block], stop_reason="tool_calls")
        yield StreamStartEvent(message_id=reply.id)
        yield StreamDoneEvent(message=reply)


async def calculate(active, root, suite=None, target="multiply"):
    client = CalculatorModel(target)
    agent = Agent(
        AgentConfig(model=ModelConfig(id="script", provider="local")),
        client,
        ToolExecutor(suite),
        active,
        ToolContext(root),
    )
    result = await agent.run("请使用可用的计算工具计算 123 × 456。")
    requests = [[t.name for t in ctx.tools] for ctx in client.contexts]
    for i, request in enumerate(requests, 1):
        print("Turn", i, request)
    assert requests == [
        ["current_unit", "search_tools"],
        *([["current_unit", "search_tools", target]] * 2),
    ]
    assert result.final_text == "56088" and not agent.exposure_status.loaded
    print("Result", result.final_text, "· after Run", agent.exposure_status.loaded)


async def main(use_mcp=False):
    reg = ToolRegistry()
    for t in [current_unit, multiply, add, hidden_multiply, disabled_multiply]:
        reg.register(t)
    if not use_mcp:
        active = reg.select(
            ["current_unit", "multiply", "add", "hidden_multiply"],
            exposure={"multiply": "deferred", "add": "deferred"},
        )
        await calculate(active, Path.cwd())
        return
    from agent_harness.mcp import MCPManager

    cfg = dict(
        transport="stdio",
        command="python",
        args=["stdio_server.py"],
        enabled=True,
        required=True,
        exposure="deferred",
        enabled_tools=["multiply", "add"],
    )
    with TemporaryDirectory() as tmp:
        async with MCPManager(
            {"calc": cfg}, base_dir=Path(__file__).resolve().parents[1] / "mcp_demo"
        ) as m:
            await calculate(
                m.combine(reg.select(["current_unit"])),
                Path(tmp),
                Builtins(Path(tmp), mode="auto-approve"),
                "mcp__calc__multiply",
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--mcp", action="store_true")
    asyncio.run(main(parser.parse_args().mcp))
