"""Run offline with python -m examples.hook_demo.run_demo."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_harness.agent import Agent, AgentConfig
from agent_harness.agent.progress import PermissionRequested
from agent_harness.core.messages import (
    AssistantMessage,
    TextBlock,
    ToolCallBlock,
    UserMessage,
)
from agent_harness.extensions import ExtensionManager
from agent_harness.hooks import BeforeToolCallResult, ToolCallDecision
from agent_harness.llm.events import StreamDoneEvent, StreamStartEvent
from agent_harness.llm.types import ContextPolicy, ModelConfig
from agent_harness.tools import ToolContext, ToolExecutor
from agent_harness.tools.approval import ApprovalBroker
from agent_harness.tools.builtins import Builtins


class Offline:
    def __init__(self):
        self.requests = []

    async def stream(self, model, context, options):
        self.requests.append(context)
        last = context.messages[-1]
        if last.role == "user" and last.content[0].text.endswith(".txt"):
            name = last.content[0].text
            block = ToolCallBlock(
                id=name, name="write", arguments={"path": name, "content": "demo"}
            )
            msg = AssistantMessage(content=[block], stop_reason="tool_calls")
        else:
            msg = AssistantMessage(content=[TextBlock(text="Done")], stop_reason="stop")
        yield StreamStartEvent(message_id=msg.id)
        yield StreamDoneEvent(message=msg)

    async def complete(self, model, context, options):
        text = context.model_dump_json()
        assert all(s in text for s in ("Goal", "Keep demo", "Preserve unresolved"))
        return AssistantMessage(
            content=[TextBlock(text="Demo summary")], stop_reason="stop"
        )


async def demo(root):
    client = Offline()
    suite = Builtins(root, mode="auto-approve", broker=ApprovalBroker())
    agent = Agent(
        AgentConfig(
            model=ModelConfig(id="offline", provider="demo"),
            context=ContextPolicy(keep_recent_tokens=1),
        ),
        client,
        ToolExecutor(suite),
        suite.active(),
        ToolContext(root),
    )
    manager = ExtensionManager()
    approvals = []

    def review(event):
        if isinstance(event, PermissionRequested):
            approvals.append(event.request.id)
            suite.broker.resolve(event.request.id, len(approvals) == 1)

    agent.subscribe(review)
    agent.register_hook(
        "before_tool_call",
        lambda e, c: BeforeToolCallResult(ToolCallDecision.REQUIRE_APPROVAL),
    )
    try:
        manager.load_file(Path(__file__).with_name("demo_extension.py"))
        manager.bind(agent)
        assert (
            await agent.run("reject")
        ).stop_reason == "hook_blocked" and not client.requests
        print("Run blocked, model calls=0")
        for path in ("protected.txt", "allow.txt", "deny.txt", "offline.txt"):
            if path == "offline.txt":
                suite.broker = None
            result = await agent.run(path)
            assert result.completed and (root / path).exists() == (path == "allow.txt")
            if path == "protected.txt":
                assert (
                    not approvals
                    and result.new_messages[-2].details["error_code"] == "hook_blocked"
                )
        assert len(approvals) == 2
        print("Block wins, approvals=2, only allow.txt written")
        hint = "Explain file changes briefly."
        assert all(c.model_dump_json().count(hint) == 1 for c in client.requests)
        assert not any(hint in m.model_dump_json() for m in agent.active_history())
        print("One temporary hint per request")
        remove = agent.register_hook("transform_context", lambda e, c: False)
        count = len(client.requests)
        assert (await agent.run("bad")).stop_reason == "context_error" and len(
            client.requests
        ) == count
        remove()
        print("Invalid projection blocked")
        agent.append_message(UserMessage(content=[TextBlock(text="demo " * 500)]))
        agent.append_message(AssistantMessage(content=[TextBlock(text="Recent")]))
        await agent.compact("Keep demo")
        print("Summary includes both guidance sources")
    finally:
        manager.dispose()
    assert (await agent.run("reject")).completed
    print("Disposed, run accepted")


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        asyncio.run(demo(Path(directory)))
