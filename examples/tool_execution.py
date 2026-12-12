import asyncio
from pathlib import Path

from agent_harness.core.messages import ToolCallBlock
from agent_harness.tools import (
    ToolContext,
    ToolExecutor,
    ToolRegistry,
    to_tool_result_message,
    tool,
)


@tool
def multiply(a: int, b: int) -> int:
    """Multiply two integers."""
    return a * b


async def main():
    registry = ToolRegistry()
    registry.register(multiply)
    active = registry.select(["multiply"])
    call = ToolCallBlock(id="call_001", name="multiply", arguments={"a": 123, "b": 456})
    result = await ToolExecutor().execute(call, active, ToolContext(Path.cwd()))
    message = to_tool_result_message(call, result)
    print(message.model_dump_json(indent=2))


if __name__ == "__main__":
    asyncio.run(main())
