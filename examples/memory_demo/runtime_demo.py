"""Run the real session and tool paths offline with a scripted model."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_harness.agent import Agent, AgentConfig
from agent_harness.agent.progress import PermissionRequested
from agent_harness.core.messages import AssistantMessage, TextBlock, ToolCallBlock
from agent_harness.llm.events import StreamDoneEvent, StreamStartEvent
from agent_harness.llm.types import ModelConfig
from agent_harness.memory import MemoryCandidate, MemoryConfig, MemoryManager
from agent_harness.session import AgentSession, SessionManager
from agent_harness.tools import ActiveToolSet, ToolContext, ToolExecutor
from agent_harness.tools.approval import ApprovalBroker
from agent_harness.tools.builtins import Builtins

MODEL = ModelConfig(id="scripted", provider="offline")
CODE = "QUARTZ-9728"


class Offline:
    def __init__(self, actions):
        self.actions = iter(actions)
        self.requests = []

    async def stream(self, model, context, options):
        self.requests.append(context)
        action = next(self.actions)
        if action:
            name, args = action
            block = ToolCallBlock(
                id=f"call-{len(self.requests)}", name=name, arguments=args
            )
        else:
            block = TextBlock(text="done")
        msg = AssistantMessage(
            content=[block], stop_reason="tool_calls" if action else "stop"
        )
        yield StreamStartEvent(message_id=msg.id)
        yield StreamDoneEvent(message=msg)


async def main(root):
    a, b = root / "A", root / "B"
    a.mkdir()
    b.mkdir()
    cfg = MemoryConfig(enabled=True, storage_path=root / "demo.db")

    def session(path, m, steps):
        broker = ApprovalBroker()
        suite = Builtins(path, mode="auto-approve", broker=broker)
        client = Offline(steps)
        agent = Agent(
            AgentConfig(model=MODEL),
            client,
            ToolExecutor(suite),
            ActiveToolSet([]),
            ToolContext(path),
            memory_manager=m,
        )

        def approval(e):
            if isinstance(e, PermissionRequested):
                # Simulate explicit user decisions for these two synthetic candidates.
                broker.resolve(e.request.id, CODE in e.request.preview)

        agent.subscribe(approval)
        s = AgentSession(
            agent, SessionManager(root / "home", path), lambda _: MODEL, "demo"
        )
        return s, client

    def note(subject, text):
        return MemoryCandidate(subject=subject, content=text, memory_type="semantic")

    with MemoryManager(config=cfg, workspace=a) as m:
        m.remember(note("release", "check the build"), scope="project")
        shared = m.remember(note("style", "Use short replies"), scope="user").record
        m.pin(shared.id, expected_revision=1)
        s, c = session(
            a,
            m,
            [
                ("write_memory", dict(subject="deployment", content=CODE)),
                ("write_memory", dict(subject="wrong", content="denied")),
                None,
            ],
        )
        try:
            r = await s.agent.run("release")
            assert r.completed and "check the build" in c.requests[0].memory_reference
            assert "check the build" not in s.manager.log.path.read_text(
                encoding="utf8"
            )
            assert m.search(CODE) and not m.search("denied")
            print("A · SDK reference, confirmed and denied tool writes")
        finally:
            s.close()

    with MemoryManager(config=cfg, workspace=a) as m:
        s, c = session(
            a, m, [None, ("search_memory", dict(query="deployment")), None, None, None]
        )
        try:
            await s.agent.run("deployment")
            assert (
                len(c.requests[0].messages) == 1
                and CODE in c.requests[0].memory_reference
            )
            print("B · fresh session with persisted knowledge")
            await s.agent.run("lookup")
            assert (
                c.requests[2].messages[-1].role == "tool"
                and CODE in c.requests[2].messages[-1].content[0].text
            )
            r = m.search(CODE)[0]
            m.update(r.id, dict(content="updated"), expected_revision=r.revision)
            await s.agent.run("deployment")
            assert (
                CODE not in c.requests[-1].model_dump_json()
                and "updated" in c.requests[-1].memory_reference
            )
            m.forget(r.id, expected_revision=r.revision + 1)
            await s.agent.run("deployment")
            assert "updated" not in c.requests[-1].memory_reference
            assert CODE in s.manager.log.path.read_text(encoding="utf8")
            print("C–E · tool result persisted, updated and forgotten values withheld")
        finally:
            s.close()

    with MemoryManager(config=cfg, workspace=b) as m:
        big = m.remember(note("long", "x" * 12000), scope="project").record
        m.pin(big.id, expected_revision=1)
        s, c = session(b, m, [None])
        try:
            await s.agent.run("release")
            ref = c.requests[0].memory_reference
            assert (
                "short replies" in ref
                and "check the build" not in ref
                and "xxx" not in ref
            )
            print("F–G · project boundaries and whole-record budget")
        finally:
            s.close()
    s, c = session(a, None, [None])
    try:
        await s.agent.run("release")
        assert not c.requests[0].memory_reference and not c.requests[0].tools
        print("H · disabled")
    finally:
        s.close()


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        asyncio.run(main(Path(folder)))
