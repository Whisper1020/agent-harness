import asyncio
import os
from pathlib import Path

from agent_harness.agent import Agent, AgentConfig
from agent_harness.agent.progress import ModelProgress, ToolCallStart
from agent_harness.config import load_config
from agent_harness.llm.client import ModelClient
from agent_harness.llm.events import TextDeltaEvent
from agent_harness.llm.types import RequestOptions
from agent_harness.tools import ToolContext, ToolExecutor, ToolRegistry, tool


@tool
def multiply(a: int, b: int) -> int:
    """Multiply two integers."""
    return a * b


def create_agent(*tools):
    path = Path(os.environ.get("HARNESS_CONFIG", "config.toml"))
    app = load_config(path)
    model = app.select_model(os.environ.get("HARNESS_MODEL"))
    registry = ToolRegistry()
    for item in tools:
        registry.register(item)
    config = AgentConfig(
        model=model,
        max_turns=5,
        tool_timeout=5,
        request_options=RequestOptions(max_tokens=256, max_retries=0, timeout=40),
    )
    return Agent(
        config,
        ModelClient(app, env_file=path.with_name(".env")),
        ToolExecutor(),
        registry.select(registry.list_names()),
        ToolContext(Path.cwd()),
        system_prompt="Answer concisely. Use requested tools and report the actual results.",
    )


def show_progress(event):
    if isinstance(event, ModelProgress) and isinstance(event.event, TextDeltaEvent):
        print(event.event.delta, end="", flush=True)
    elif isinstance(event, ToolCallStart):
        print(f"\nTool: {event.tool_name}")


async def single_run(agent):
    result = await agent.run(
        "请使用 multiply 工具计算 123 × 456。", on_progress=show_progress
    )
    print(
        "\n",
        result.run_id,
        result.stop_reason,
        result.turn_count,
        result.model_call_count,
        result.tool_call_count,
    )
    return result


if __name__ == "__main__":
    asyncio.run(single_run(create_agent(multiply)))
