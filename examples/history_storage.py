"""Offline session storage benchmark. Run from an editable installation."""

import asyncio
import json
import subprocess
import sys
import tempfile
import tracemalloc
from pathlib import Path
from time import perf_counter

from agent_harness.agent import Agent, AgentConfig
from agent_harness.core.messages import (
    AssistantMessage,
    ProviderMessageData,
    TextBlock,
    ToolCallBlock,
    ToolResultMessage,
    UserMessage,
)
from agent_harness.llm.events import StreamDoneEvent, StreamStartEvent
from agent_harness.llm.types import ContextPolicy, ModelConfig
from agent_harness.session import AgentSession, SessionManager
from agent_harness.session.entries import MessageEntry
from agent_harness.tools import ToolContext, ToolExecutor, ToolRegistry

MODEL = ModelConfig(id="offline", provider="test")


def reply(text):
    return AssistantMessage(content=[TextBlock(text=text)], stop_reason="stop")


class Local:
    async def complete(self, *args):
        return reply("Synthetic history summary")

    async def stream(self, *args):
        answer = reply("OK")
        yield StreamStartEvent(message_id=answer.id)
        yield StreamDoneEvent(message=answer)


def bind(manager):
    agent = Agent(
        AgentConfig(model=MODEL, context=ContextPolicy(keep_recent_tokens=1)),
        Local(),
        ToolExecutor(),
        ToolRegistry().select([]),
        ToolContext(Path(manager.cwd)),
    )
    return AgentSession(agent, manager, lambda _: MODEL, "offline")


async def generate(root, n):
    m = SessionManager(root, root)
    try:
        blob = "x" * 4096
        m.model("offline", MODEL)
        for i in range(n // 4):
            m.commit(UserMessage(content=[TextBlock(text=f"task {i}")]))
            m.commit(
                AssistantMessage(
                    content=[
                        TextBlock(text=blob),
                        ToolCallBlock(id=str(i), name="read", arguments={}),
                    ],
                    stop_reason="tool_calls",
                    provider_data=ProviderMessageData(
                        provider="test",
                        protocol="offline",
                        model="offline",
                        endpoint="local",
                        prefix_digest=str(i),
                        items=[{"opaque": blob}],
                    ),
                )
            )
            m.commit(
                ToolResultMessage(
                    tool_call_id=str(i),
                    tool_name="read",
                    content=[TextBlock(text=blob)],
                )
            )
            m.commit(reply("done"))
        s = bind(m)
        await s.agent.compact()
        s.agent.append_message(UserMessage(content=[TextBlock(text=blob)]))
        s.agent.append_message(reply("recent"))
        await s.agent.compact()
        return m.id
    finally:
        m.close()


async def measure(root, sid):
    tracemalloc.start()
    start = perf_counter()
    m = SessionManager(root, root, session_id=sid)
    opened = perf_counter()
    current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    with m.log.path.open("rb") as f:
        records = sum(1 for _ in f)
    nodes = len(m._nodes)
    messages = len(m.message_ids)
    file_size = m.log.path.stat().st_size
    body_nodes = sum(isinstance(v, MessageEntry) for v in m._nodes.values())
    reads = 0
    read = m.log.read

    def count(location):
        nonlocal reads
        reads += 1
        return read(location)

    m.log.read = count
    start_bind = perf_counter()
    s = bind(m)
    try:
        bound = perf_counter()
        leaf = m.head
        size = len(s.agent.state.messages)
        load_reads = reads
        assert size == 2 and not body_nodes and load_reads == 3
        tracemalloc.start()
        start_tree = perf_counter()
        tree = s.command("/tree", "")
        tree_seconds = perf_counter() - start_tree
        _, tree_peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        tree_chars = len(tree)
        tree_reads = reads - load_reads
        assert tree_reads == 0 and tree.count("\n") == nodes
        assert tree_chars < 200 * nodes and tree.endswith("[active]")
        del tree
        result = await s.agent.run("next")
        assert result.completed
        run_reads = reads - load_reads
        assert run_reads == 0
        start_nav = perf_counter()
        s.command("/tree", leaf)
        end_nav = perf_counter()
        fork = m.fork(leaf)
        fork.close()
        end = perf_counter()
        print(
            json.dumps(
                dict(
                    records=records,
                    nodes=nodes,
                    messages=messages,
                    effective=size,
                    body_nodes=body_nodes,
                    file_MiB=round(file_size / 2**20, 2),
                    open_s=round(opened - start, 4),
                    live_MiB=round(current / 2**20, 2),
                    peak_MiB=round(peak / 2**20, 2),
                    bind_s=round(bound - start_bind, 4),
                    bind_reads=load_reads,
                    run_reads=run_reads,
                    tree_reads=tree_reads,
                    tree_chars=tree_chars,
                    tree_peak_MiB=round(tree_peak / 2**20, 2),
                    tree_s=round(tree_seconds, 4),
                    navigate_s=round(end_nav - start_nav, 4),
                    fork_s=round(end - end_nav, 4),
                )
            )
        )
    finally:
        s.close()


if __name__ == "__main__":
    if sys.argv[1:2] == ["--measure"]:
        asyncio.run(measure(Path(sys.argv[2]), sys.argv[3]))
    else:
        for count in map(int, sys.argv[1:] or ["1000", "10000"]):
            if count < 4 or count % 4:
                raise SystemExit("Use positive multiples of four.")
            with tempfile.TemporaryDirectory() as directory:
                session_id = asyncio.run(generate(Path(directory), count))
                subprocess.run(
                    [sys.executable, __file__, "--measure", directory, session_id],
                    check=True,
                )
