"""Real MCP transports with a local scripted ModelClient, no model credentials."""

import asyncio
import json
import tempfile
from pathlib import Path

from agent_harness.agent import Agent, AgentConfig
from agent_harness.config import load_config
from agent_harness.core.messages import AssistantMessage, TextBlock, ToolCallBlock
from agent_harness.llm.events import StreamDoneEvent, StreamStartEvent
from agent_harness.llm.types import ModelConfig
from agent_harness.mcp import MCPManager
from agent_harness.tools import ToolContext, ToolExecutor
from agent_harness.tools.builtins import Builtins

if __package__:
    from .http_server import listener
else:
    from http_server import listener

HERE = Path(__file__).resolve().parent


def multiply(server):
    return ToolCallBlock(
        id="calc", name=f"mcp__{server}__multiply", arguments={"a": 123, "b": 456}
    )


class CalculatorModel:
    async def stream(self, model, context, options):
        last = context.messages[-1]
        if last.role == "tool":
            assert not last.is_error
            value = json.loads(last.content[0].text)["result"]
            reply = AssistantMessage(
                content=[TextBlock(text=str(value))], stop_reason="stop"
            )
        else:
            assert multiply("web").name in {tool.name for tool in context.tools}
            reply = AssistantMessage(
                content=[multiply("web")], stop_reason="tool_calls"
            )
        yield StreamStartEvent(message_id=reply.id)
        yield StreamDoneEvent(message=reply)


async def demo(workspace, url):
    configs = load_config(HERE / "config.example.toml").mcp_servers
    configs["web"] = configs["web"].model_copy(
        update={"enabled": True, "required": True, "url": url}
    )
    suite = Builtins(workspace, mode="auto-approve")
    executor = ToolExecutor(suite)
    context = ToolContext(workspace)
    async with MCPManager(
        configs, base_dir=HERE, reserved=suite.registry.list_names()
    ) as manager:
        active = manager.combine(suite.active())
        for name in configs:
            print(manager.describe(name))
            result = await executor.execute(multiply(name), active, context)
            print(name, result.content[0].text)
            assert (
                not result.is_error
                and json.loads(result.content[0].text)["result"] == 56088
            )
        agent = Agent(
            AgentConfig(model=ModelConfig(id="demo", provider="local")),
            CalculatorModel(),
            executor,
            active,
            context,
        )
        result = await agent.run("Calculate 123 x 456.")
        assert result.completed and result.final_text == "56088"
        print("Agent:", result.final_text)
    print(manager.describe())


async def main():
    with tempfile.TemporaryDirectory(prefix="harness-demo-") as folder:
        async with listener() as url:
            await demo(Path(folder), url)


if __name__ == "__main__":
    asyncio.run(main())
