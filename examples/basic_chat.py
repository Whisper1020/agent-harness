import asyncio
import os
from pathlib import Path

from agent_harness.config import load_config
from agent_harness.core.messages import SystemMessage, TextBlock, UserMessage
from agent_harness.llm.client import ModelClient
from agent_harness.llm.types import ModelContext


async def main():
    path = Path(os.environ.get("HARNESS_CONFIG", "config.toml"))
    config = load_config(path)
    model = config.select_model(os.environ.get("HARNESS_MODEL"))
    client = ModelClient(config, env_file=path.with_name(".env"))
    context = ModelContext(
        messages=[
            SystemMessage(content=[TextBlock(text="请简洁回答。")]),
            UserMessage(content=[TextBlock(text="为什么天空是蓝色的？")]),
        ]
    )
    reply = await client.complete(model, context)
    print("".join(b.text for b in reply.content if isinstance(b, TextBlock)))
    print("Stop:", reply.stop_reason, "Usage:", reply.usage)


if __name__ == "__main__":
    asyncio.run(main())
