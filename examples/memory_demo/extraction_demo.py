"""Offline, synthetic extraction through real AgentSession, JSONL and SQLite."""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_harness.agent import Agent, AgentConfig
from agent_harness.core.messages import AssistantMessage, TextBlock
from agent_harness.memory import MemoryConfig, MemoryManager
from agent_harness.session import AgentSession, SessionManager
from agent_harness.tools import ActiveToolSet, ToolContext, ToolExecutor

from .runtime_demo import MODEL, Offline

FACT = "当前项目的测试环境叫 HARNESS-7429，后续项目测试都使用这个环境。"
PROCESS = "当前项目每次交接前必须先核对清单。"
SAME = "本项目统一使用 HARNESS-7429 作为测试环境。"
CONFLICT = "当前项目的测试环境改为 HARNESS-8888。"


class Synthetic(Offline):
    """An intentionally over-eager extractor. This does not measure model ability."""

    def __init__(self, actions=None):
        super().__init__(actions or [None] * 32)
        self.aux = []

    async def complete(self, model, context, options):
        assert not context.tools and not context.memory_reference
        rows = json.loads(context.messages[-1].content[0].text)
        self.aux.append(rows)
        if "index" in rows[0]:
            actions = {SAME: "NOOP", CONFLICT: "CONFLICT"}
            data = dict(
                decisions=[
                    dict(index=r["index"], action=actions.get(r["content"], "ADD"))
                    for r in rows
                ]
            )
        else:
            data = dict(
                candidates=[
                    dict(
                        type="procedural" if r["text"] == PROCESS else "semantic",
                        scope="project",
                        content=r["text"],
                        evidence_ids=[r["id"]],
                        reason="Synthetic fixture",
                    )
                    for r in rows
                ]
            )
        return AssistantMessage(
            content=[TextBlock(text=json.dumps(data, ensure_ascii=False))],
            stop_reason="stop",
        )


def open_session(root, memory, client, *, model=MODEL, home=None):
    agent = Agent(
        AgentConfig(model=model),
        client,
        ToolExecutor(),
        ActiveToolSet([]),
        ToolContext(root),
        memory_manager=memory,
        memory_tools=False,
    )
    return AgentSession(
        agent,
        SessionManager(home or root / "sessions-home", root),
        lambda _: model,
        "offline",
    )


async def main(root):
    cfg = MemoryConfig(
        enabled=True,
        storage_path=root / "demo.db",
        extraction=dict(enabled=True, auto_add=True),
    )
    with MemoryManager(workspace=root, config=cfg) as memory:
        a = open_session(root, memory, Synthetic())
        for line in [FACT, PROCESS, FACT, SAME, CONFLICT]:
            assert (await a.agent.run(line)).completed
        stats = await a.scheduler.wait_idle()
        assert (
            stats.runs == 5
            and stats.added == 2
            and stats.conflicts == 1
            and stats.duplicates == 2
        )
        print("Session A", stats)
        await a.aclose()
        client = Synthetic()
        b = open_session(root, memory, client)
        await b.agent.run("当前项目应该使用哪个测试环境？")
        assert "HARNESS-7429" in client.requests[-1].memory_reference
        print("Session B received HARNESS-7429 in its memory reference")
        await b.agent.run(FACT)
        assert (await b.scheduler.process_pending()).duplicates == 1
        record = next(r for r in memory.list_memories() if r.content == FACT)
        memory.forget(record.id, expected_revision=record.revision)
        b.command("/fork", "")
        await b.agent.run(FACT)
        assert (await b.scheduler.process_pending()).rejected == 1
        assert [r.content for r in memory.list_memories()] == [PROCESS]
        print("Repeat, delete and fork passed. Remaining:", PROCESS)
        await b.aclose()


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        asyncio.run(main(Path(folder)))
