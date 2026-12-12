import asyncio
import os
from contextlib import aclosing
from pathlib import Path

from agent_harness.config import load_config
from agent_harness.core.messages import TextBlock, UserMessage
from agent_harness.llm.client import ModelClient
from agent_harness.llm.events import StreamDoneEvent, TextDeltaEvent, ToolCallDeltaEvent
from agent_harness.llm.types import ModelContext


async def main():
    path = Path(os.environ.get("HARNESS_CONFIG", "config.toml"))
    config = load_config(path)
    model = config.select_model(os.environ.get("HARNESS_MODEL"))
    client = ModelClient(config, env_file=path.with_name(".env"))
    context = ModelContext(
        messages=[UserMessage(content=[TextBlock(text="用两句话介绍极光。")])]
    )
    async with aclosing(client.stream(model, context)) as events:
        async for event in events:
            if isinstance(event, TextDeltaEvent):
                print(event.delta, end="", flush=True)
            elif isinstance(event, ToolCallDeltaEvent):
                print(
                    "Tool delta:",
                    event.content_index,
                    event.tool_name,
                    event.arguments_delta,
                )
            elif isinstance(event, StreamDoneEvent):
                print(
                    "\nStop:", event.message.stop_reason, "Usage:", event.message.usage
                )


if __name__ == "__main__":
    asyncio.run(main())
