import asyncio
import os
from pathlib import Path

from agent_harness.config import load_config
from agent_harness.core.messages import (
    TextBlock,
    ToolCallBlock,
    UserMessage,
)
from agent_harness.llm.client import ModelClient
from agent_harness.llm.types import ModelContext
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
    path = Path(os.environ.get("HARNESS_CONFIG", "config.toml"))
    config = load_config(path)
    model = config.select_model(os.environ.get("HARNESS_MODEL"))
    client = ModelClient(config, env_file=path.with_name(".env"))
    registry = ToolRegistry()
    registry.register(multiply)
    active = registry.select(["multiply"])
    question = UserMessage(
        content=[TextBlock(text="请使用 multiply 工具计算 123 × 456。")]
    )
    context = ModelContext(messages=[question], tools=active.get_definitions())
    reply = await client.complete(model, context)
    calls = [b for b in reply.content if isinstance(b, ToolCallBlock)]
    if (
        reply.stop_reason != "tool_calls"
        or len(calls) != 1
        or calls[0].name != "multiply"
    ):
        raise ValueError("Expected one completed multiply call")
    call = calls[0]
    args = call.arguments
    if (
        args is None
        or args.keys() != {"a", "b"}
        or any(type(v) is not int for v in args.values())
        or (args["a"], args["b"]) not in {(123, 456), (456, 123)}
    ):
        raise ValueError("Expected integer operands 123 and 456")
    executed = await ToolExecutor().execute(call, active, ToolContext(Path.cwd()))
    if executed.is_error:
        raise ValueError("The multiply tool failed.")
    result = to_tool_result_message(call, executed)
    print("Local product:", result.content[0].text)
    final = await client.complete(
        model, ModelContext(messages=[question, reply, result])
    )
    answer = "".join(b.text for b in final.content if isinstance(b, TextBlock))
    if final.stop_reason != "stop" or "56088" not in answer.replace(",", ""):
        raise ValueError("Final response did not confirm the expected product")
    print(answer)


if __name__ == "__main__":
    asyncio.run(main())
