"""Cross-module regression cases added during the second review."""

import asyncio
import threading

import pytest

from agent_harness.agent.progress import TurnStart
from agent_harness.hooks import TransformContextResult
from agent_harness.llm.errors import ContextOverflow
from agent_harness.llm.types import RequestOptions
from agent_harness.memory.context import REMOVED
from agent_harness.skills import SkillRegistry
from tests.test_agent_runtime import batch, call, reply
from tests.test_memory import manager
from tests.test_memory_runtime import (
    TOKEN,
    attach,
    build,
    saved,
    search,
    tool_results,
    wire,
    write,
)
from tests.test_session import MODEL
from tests.test_skills import make

pytestmark = pytest.mark.asyncio


async def test_skill_material_not_a_query(tmp_path):
    m = manager(tmp_path)
    saved(m)
    saved(m, subject="pinned", content="inline", pin=True)
    reg = SkillRegistry()
    reg.register(make(tmp_path, body="Use release_code carefully."))
    a, c, _ = build(tmp_path, m, [reply()])
    a.set_skills(reg.select())
    assert (await a.run("independent", skill="review")).completed
    ctx = c.contexts[0]
    assert "release_code" in ctx.model_dump_json() and "inline" in ctx.memory_reference
    assert TOKEN not in ctx.memory_reference


async def test_rebuild_after_overflow(tmp_path):
    m = manager(tmp_path)
    saved(m, pin=True)
    a, c, _ = build(tmp_path, m, [ContextOverflow("capacity"), reply()])
    r = await a.run("task")
    assert r.completed and r.compaction_attempts == 0 and len(c.contexts) == 2
    assert (
        TOKEN in c.contexts[0].memory_reference and not c.contexts[1].memory_reference
    )


async def test_before_and_after_awaited_transform(tmp_path):
    m = manager(tmp_path)
    r = saved(m)
    a, c, _ = build(tmp_path, m, [batch(search()), batch(call()), reply()])
    seen = []

    async def change(event, ctx):
        if len(event.messages) > 1:
            seen.append(TOKEN in str(event.messages))
            if len(seen) == 1:
                manager(tmp_path).forget(r.id, expected_revision=1)
        return TransformContextResult(event.messages)

    a.register_hook("transform_context", change)
    result = await a.run("release_code")
    assert result.completed and seen == [True, False]
    assert all(TOKEN not in str(wire(ctx)) for ctx in c.contexts[1:])
    assert TOKEN in str(tool_results(result)[0])


async def test_cancel_writer_drains(tmp_path, monkeypatch):
    m = manager(tmp_path)
    started = threading.Event()
    release = threading.Event()
    original = m.remember

    def slow(*args, **kwargs):
        started.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(m, "remember", slow)
    a, c, _ = build(tmp_path, m, [batch(write())], approve=True)
    ss = attach(a, tmp_path)
    try:
        task = asyncio.create_task(a.run("save"))
        assert await asyncio.to_thread(started.wait, 3)
        a.cancel()
        await asyncio.sleep(0.02)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        r = a.state.last_result
        assert (
            r.stop_reason == "cancelled"
            and a.requires_recovery
            and a.memory_snapshot is None
        )
        (row,) = m.list_memories()
        a.recover_interrupted_run(acknowledge_uncertain_execution=True)
        assert m.list_memories() == (row,) and len(c.contexts) == 1
    finally:
        release.set()
        ss.close()


async def test_followup_reselects(tmp_path):
    m = manager(tmp_path)
    saved(m)
    a, c, _ = build(tmp_path, m, [reply(), reply()])

    def enqueue(event):
        if isinstance(event, TurnStart) and event.turn_index == 1:
            a.follow_up("release_code")

    a.subscribe(enqueue)
    assert (await a.run("independent")).completed
    assert (
        not c.contexts[0].memory_reference and TOKEN in c.contexts[1].memory_reference
    )


async def test_scope_search_and_tool_choice(tmp_path):
    m = manager(tmp_path, user_scope=False, retrieval_token_budget=0)
    saved(manager(tmp_path), scope="user")
    a, c, _ = build(
        tmp_path,
        m,
        [batch(search(scope="user"), search("unknown", scope="all")), reply()],
    )
    first, second = tool_results(await a.run("lookup"))
    assert (
        first.message.is_error
        and not second.message.is_error
        and TOKEN not in str(c.contexts)
    )
    a, c, _ = build(tmp_path, m, [batch(search()), reply()])
    a.set_config(
        a._config.model_copy(
            update=dict(request_options=RequestOptions(tool_choice="none"))
        )
    )
    r = await a.run("lookup")
    assert tool_results(r)[0].details["error_code"] == "tool_not_available"
    model = MODEL.model_copy(update=dict(supports_tools=False))
    a, c, _ = build(tmp_path, m, [reply()], model=model)
    assert (await a.run("task")).completed and not c.contexts[0].tools


async def test_tree_keeps_current_version(tmp_path):
    m = manager(tmp_path)
    r = saved(m)
    a, c, _ = build(tmp_path, m, [reply(), reply(), reply()])
    ss = attach(a, tmp_path)
    try:
        await a.run("release_code")
        old = ss.manager.head
        await a.run("other")
        m.update(r.id, dict(content="new-release"), expected_revision=1)
        ss.command("/tree", old)
        await a.run("release_code")
        assert "new-release" in c.contexts[-1].memory_reference and TOKEN not in str(
            wire(c.contexts[-1])
        )
    finally:
        ss.close()


async def test_closed_history_does_not_open_db(tmp_path, monkeypatch):
    m = manager(tmp_path)
    saved(m)
    a, _, _ = build(tmp_path, m, [batch(search()), reply()])
    ss = attach(a, tmp_path)
    sid = ss.manager.id
    try:
        await a.run("lookup")
    finally:
        ss.close()
    a, c, _ = build(tmp_path, manager(tmp_path, use_memory=False), [reply()])
    ss = attach(a, tmp_path, sid)
    try:

        def fail(*args, **kwargs):
            raise AssertionError("storage was opened")

        monkeypatch.setattr("sqlite3.connect", fail)
        assert (await a.run("continue")).completed
        assert REMOVED in str(wire(c.contexts[-1])) and TOKEN not in str(
            wire(c.contexts[-1])
        )
    finally:
        ss.close()


async def test_cli_off(tmp_path):
    from agent_harness.cli.dispatch import Dispatch
    from agent_harness.memory import MemoryConfig, MemoryManager

    path = tmp_path / "off" / "memory.db"
    m = MemoryManager(config=MemoryConfig(storage_path=path))
    a, _, _ = build(tmp_path, m, [])
    d = Dispatch(a, "unit", {}, None)
    assert "enabled = true" in d.execute("/memory", "")
    assert not path.parent.exists() and not a.state.messages
