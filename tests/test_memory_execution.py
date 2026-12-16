import pytest

from agent_harness.agent.progress import PermissionRequested, TurnStart
from agent_harness.core.messages import TextBlock
from agent_harness.hooks import (
    BeforeToolCallResult,
    ToolCallDecision,
    TransformContextResult,
)
from agent_harness.llm.types import ContextPolicy
from agent_harness.memory import MemoryAccessError
from agent_harness.memory.context import META, REMOVED, task_query
from agent_harness.session import AgentSession, SessionError, SessionManager
from agent_harness.tools import ToolExecutor, tool
from agent_harness.tools.builtins import Builtins
from agent_harness.tools.errors import ToolRegistrationError
from agent_harness.tools.result import ToolResult
from tests.test_agent_runtime import batch, call, reply
from tests.test_effective_history import user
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

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    "decision", ["allow", "deny", "no_channel", "hook", "read_only", "no_policy"]
)
async def test_confirmation(tmp_path, decision):
    m = manager(tmp_path)
    policy = (
        Builtins(
            tmp_path, mode="read-only" if decision == "read_only" else "auto-approve"
        )
        if decision in {"read_only", "no_channel"}
        else None
    )
    a, c, requests = build(
        tmp_path,
        m,
        [batch(write(scope="user")), reply()],
        approve=decision == "allow",
        policy=policy,
    )
    if decision == "hook":
        a.register_hook(
            "before_tool_call",
            lambda e, ctx: BeforeToolCallResult(ToolCallDecision.BLOCK, "no"),
        )
    if decision == "no_policy":
        a._executor = ToolExecutor()
    ss = attach(a, tmp_path)
    try:
        result = await a.run("save")
        (w,) = tool_results(result)
        assert bool(requests) == (decision in {"allow", "deny"})
        if requests:
            assert (
                "shared across projects" in requests[0].operation
                and TOKEN in requests[0].preview
            )
        if decision == "allow":
            r = m.list_memories()[0]
            assert (
                w.details["status"] == "added"
                and r.content == TOKEN
                and r.scope == "user"
                and not r.pinned
            )
            source = r.sources[0]
            assert (
                source.session_id == ss.manager.id
                and source.run_id == result.run_id
                and source.tool_call_id == "w"
            )
            assert ss.manager.get_entry(source.entry_id).message.id == source.message_id
        else:
            assert not m.list_memories() and w.message.is_error
            assert w.details["error_code"] == (
                "hook_blocked" if decision == "hook" else "permission_denied"
            )
    finally:
        ss.close()


@pytest.mark.parametrize(
    "kwargs",
    [
        dict(pinned=True),
        dict(scope_id="other"),
        dict(scope="other"),
        dict(sources=[]),
        dict(content="sk-" + "a" * 32),
        dict(content=" "),
        dict(content="中" * 6000),
    ],
)
async def test_reject_before_approval(tmp_path, kwargs):
    m = manager(tmp_path)
    a, _, requests = build(tmp_path, m, [batch(write(**kwargs)), reply()], approve=True)
    result = await a.run("save")
    assert (
        not requests
        and tool_results(result)[0].message.is_error
        and not m.list_memories()
    )


async def test_concurrent_conflict_and_forget(tmp_path):
    m = manager(tmp_path)
    other = manager(tmp_path)
    a, c, requests = build(
        tmp_path,
        m,
        [
            batch(write(), write("d"), write("c", content="edited")),
            reply(),
            batch(write("again")),
            reply(),
        ],
        approve=True,
    )
    result = await a.run("save")
    assert [w.details["status"] for w in tool_results(result)] == [
        "added",
        "merged",
        "conflict",
    ]
    assert "conflict" in requests[-1].operation
    (r,) = m.list_memories()
    assert len(r.sources) == 2 and r.content == TOKEN
    other.forget(r.id, expected_revision=r.revision)
    result = await a.run("again")
    assert (
        tool_results(result)[0].details["status"] == "blocked" and not m.list_memories()
    )


async def test_race_during_approval(tmp_path):
    m = manager(tmp_path)
    a, _, _ = build(tmp_path, m, [batch(write()), reply()], approve=True)

    def race(event):
        if isinstance(event, PermissionRequested):
            saved(manager(tmp_path), content="different")

    a.subscribe(race)
    assert tool_results(await a.run("save"))[0].details["status"] == "conflict"
    assert m.list_memories()[0].content == "different"


async def test_session_failure_after_sqlite(tmp_path, monkeypatch):
    m = manager(tmp_path)
    a, c, _ = build(tmp_path, m, [batch(write())], approve=True)
    ss = attach(a, tmp_path)
    sid = ss.manager.id
    original = ss.manager.log.append

    def fail(record):
        if (
            getattr(getattr(record, "message", None), "role", None)
            == "agent_tool_result"
        ):
            raise SessionError("disk full")
        original(record)

    monkeypatch.setattr(ss.manager.log, "append", fail)
    try:
        with pytest.raises(SessionError):
            await a.run("save")
        assert a.memory_snapshot is None and len(c.contexts) == 1
        (r,) = m.list_memories()
        assert r.sources[0].tool_call_id == "w"
    finally:
        ss.close()
    a, c, _ = build(tmp_path, m, [])
    ss = attach(a, tmp_path, sid)
    try:
        assert a.requires_recovery
        m.forget(r.id, expected_revision=r.revision)
        a.recover_interrupted_run(acknowledge_uncertain_execution=True)
        assert not m.list_memories() and not c.contexts
        assert "execution_unknown" in str(a.state.messages[-1].details)
    finally:
        ss.close()


async def test_mixed_and_limit(tmp_path):
    m = manager(tmp_path, search_max_limit=2, retrieval_token_budget=0)
    saved(m, subject="release_code.1", content="oldest")
    # Give the invalidated row a second ranking signal even on tied timestamps.
    stale = saved(m, subject="release_code.2", content="mixed release_code")
    saved(m)
    a, c, _ = build(
        tmp_path,
        m,
        [
            batch(
                search(limit=32),
                search("s2", scope_id="guess"),
                search("s3", query="zzznohit"),
            ),
            reply(),
        ],
    )

    def delete(e):
        if isinstance(e, TurnStart) and e.turn_index == 2:
            m.forget(stale.id, expected_revision=1)

    a.subscribe(delete)
    result = await a.run("test")
    one, two, three = tool_results(result)
    assert (
        len(one.details[META]) == 2
        and str(stale.id) in {v[0] for v in one.details[META]}
        and '"omitted":true' in one.message.content[0].text
    )
    assert two.message.is_error and '"matches":[]' in three.message.content[0].text
    assert REMOVED in str(wire(c.contexts[-1])) and TOKEN not in str(
        wire(c.contexts[-1])
    )


async def test_spoof_and_collision(tmp_path):
    @tool
    def search_memory(query: str):
        return ToolResult(content=[TextBlock(text="plain")], details={META: [["fake"]]})

    m = manager(tmp_path)
    with pytest.raises(ToolRegistrationError):
        build(tmp_path, m, [], tools=[search_memory])
    a, c, _ = build(tmp_path, None, [batch(search()), reply()], tools=[search_memory])
    a._executor = ToolExecutor()
    out = await a.run("test")
    assert (
        "plain" in str(wire(c.contexts[-1]))
        and META not in tool_results(out)[0].details
    )


async def test_broken_store(tmp_path, caplog):
    m = manager(tmp_path)
    (tmp_path / "memory.db").write_bytes(b"corrupt")
    a, c, _ = build(tmp_path, m, [batch(search(), write()), reply()])
    r = await a.run("release_code")
    assert r.completed and all(w.message.is_error for w in tool_results(r))
    assert "Memory unavailable" in caplog.text and all(
        not ctx.memory_reference for ctx in c.contexts
    )


async def test_budget_and_steering(tmp_path):
    m = manager(tmp_path, core_token_budget=300)
    saved(m, subject="too.big", pin=True, content="内容" * 1000)
    saved(m, subject="small", pin=True, content="brief")
    saved(m)
    a, c, _ = build(tmp_path, m, [batch(call()), reply()])
    state = []

    def steer(e):
        if isinstance(e, TurnStart) and e.turn_index == 2:
            a.steer("release_code")
        if a.memory_snapshot:
            state.append(a.memory_snapshot)

    a.subscribe(steer)
    assert (await a.run("unrelated")).completed
    assert (
        TOKEN not in c.contexts[0].memory_reference
        and TOKEN in c.contexts[-1].memory_reference
    )
    assert all(
        "brief" in ctx.memory_reference and "内容" not in ctx.memory_reference
        for ctx in c.contexts
    )
    assert any(s.omitted for s in state)
    assert task_query([user("release_code"), user("继续")]) == "release_code"
    assert not task_query([user("???")])
    model = MODEL.model_copy(update=dict(context_window=180))
    a, c, _ = build(tmp_path, m, [reply()], memory_tools=False, model=model)
    result = await a.run("release_code")
    assert (
        result.completed
        and result.compaction_attempts == 0
        and not c.contexts[0].memory_reference
    )


async def test_summary_and_hook(tmp_path):
    m = manager(tmp_path)
    saved(m, pin=True)
    a, c, _ = build(tmp_path, m, [batch(search()), reply(), reply()])
    a.set_config(
        a._config.model_copy(update=dict(context=ContextPolicy(keep_recent_tokens=1)))
    )
    sums = []

    async def complete(model, ctx, options):
        sums.append(ctx)
        return reply(TextBlock(text="ok"))

    c.complete = complete
    seen = []

    def hook(event, ctx):
        seen.append(len(event.messages))
        return TransformContextResult(event.messages)

    a.register_hook("transform_context", hook)
    await a.run("find")
    a.append_message(user("new topic"))
    await a.compact()
    assert sums and not sums[0].tools and not sums[0].memory_reference
    assert (
        TOKEN not in sums[0].model_dump_json() and REMOVED in sums[0].model_dump_json()
    )
    assert (
        (await a.run("next")).completed
        and seen
        and TOKEN in c.contexts[-1].memory_reference
    )
    assert len(m.list_memories()) == 1


async def test_session_mismatch(tmp_path):
    m = manager(tmp_path)
    other = tmp_path / "b"
    other.mkdir()
    with pytest.raises(MemoryAccessError):
        build(other, m, [])
    a, c, _ = build(tmp_path, m, [])
    ss = SessionManager(tmp_path / "home", other)
    try:
        with pytest.raises(MemoryAccessError):
            AgentSession(a, ss, lambda _: MODEL, "test")
    finally:
        ss.close()
