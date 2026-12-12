"""Run with python -m examples.extension_demo.run_demo."""

import asyncio
from pathlib import Path

from agent_harness.agent import Agent, AgentConfig
from agent_harness.core.messages import AssistantMessage, TextBlock, ToolCallBlock
from agent_harness.extensions import ExtensionManager
from agent_harness.llm.events import StreamDoneEvent, StreamStartEvent
from agent_harness.llm.types import ModelConfig
from agent_harness.tools import (
    ActiveToolSet,
    PermissionDecision,
    ToolContext,
    ToolExecutor,
)


class Offline:
    async def stream(self, model, context, options):
        last = context.messages[-1]
        if last.role == "user":
            self.visible = [item.name for item in context.tools]
            # Deliberately request the tool even when hidden to verify enforcement.
            block = ToolCallBlock(
                id="call-1", name="word_count", arguments={"text": "one two three"}
            )
            message = AssistantMessage(content=[block], stop_reason="tool_calls")
        else:
            assert last.role == "tool" and last.tool_call_id == "call-1"
            message = AssistantMessage(
                content=[TextBlock(text=last.content[0].text)], stop_reason="stop"
            )
        yield StreamStartEvent(message_id=message.id)
        yield StreamDoneEvent(message=message)


class Deny:
    async def check(self, call, validated_args, context):
        return PermissionDecision(False)


async def demo(mode):
    model = Offline()
    agent = Agent(
        AgentConfig(model=ModelConfig(id="offline", provider="demo")),
        model,
        ToolExecutor(Deny() if mode == "denied" else None),
        ActiveToolSet([]),
        ToolContext(Path.cwd()),
    )
    manager = ExtensionManager()
    enabled = [] if mode == "disabled" else ["word_count"]
    try:
        manager.load_file(Path(__file__).with_name("demo_extension.py"))
        manager.bind(agent, enable=enabled)
        result = await agent.run("Count the words in 'one two three'.")
        assert result.completed and model.visible == enabled
        assert (
            result.final_text
            == {
                "enabled": "3",
                "disabled": "Tool is not enabled.",
                "denied": "Permission denied for this operation.",
            }[mode]
        )
        status = manager.execute("ext-status")
        assert "['result']" in status
        print(mode, result.final_text, status)
    finally:
        manager.dispose()
    assert not manager.commands and (await agent.context_usage()).tools == 0


async def main():
    for mode in ("enabled", "disabled", "denied"):
        await demo(mode)


if __name__ == "__main__":
    asyncio.run(main())
