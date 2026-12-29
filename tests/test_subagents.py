"""Real Runtime, deterministic protocol streams and synchronization barriers."""

import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest
from pydantic import ValidationError

from agent_harness.agent import Agent, AgentConfig
from agent_harness.agent.errors import PersistenceError
from agent_harness.agent.progress import (
    MessageCommitted,
    ModelProgress,
    RunEnd,
    RunStart,
)
from agent_harness.cli.renderer import Renderer
from agent_harness.core.messages import TextBlock, Usage
from agent_harness.hooks import BeforeToolCallResult, ToolCallDecision
from agent_harness.llm.accounting import http_attempt, submitted
from agent_harness.llm.errors import ModelRequestError
from agent_harness.llm.events import StreamDoneEvent, StreamStartEvent
from agent_harness.llm.types import ContextPolicy, RequestOptions
from agent_harness.session import AgentSession, SessionManager
from agent_harness.subagents import (
    Status,
    SubagentConfig,
    SubagentEvent,
    SubagentPolicy,
)
from agent_harness.tools import (
    ActiveToolSet,
    PermissionDecision,
    ToolContext,
    ToolExecutor,
    tool,
)
from agent_harness.tools.builtins import Builtins
from agent_harness.tui.adapter import AgentUIAdapter
from examples.subagents import Offline, make_agent
from tests.test_agent_runtime import batch, call, reply, setup
from tests.test_phase15 import wire as wire
from tests.test_session import MODEL

ON = SubagentPolicy(enabled=True)
U = Usage(
    input_tokens=13,
    output_tokens=4,
    cached_input_tokens=3,
    reasoning_tokens=2,
    cache_creation_input_tokens=1,
)


def answer(text="ok", usage=U):
    return reply(TextBlock(text=text), usage=usage)


def spawn(i="spawn", **kwargs):
    return call(i, "spawn_agent", {"task": i, **kwargs})


def parent(ctx):
    return any(t.name == "spawn_agent" for t in ctx.tools)


def ids(ctx):
    return [
        json.loads(m.content[0].text)["agent_id"]
        for m in ctx.messages
        if m.role == "tool" and m.tool_name == "spawn_agent" and not m.is_error
    ]


class Client:
    reports_http = True
    reports_submission = True

    def __init__(self, step):
        self.step = step
        self.contexts = []
        self.open = 0

    async def stream(self, model, ctx, opts):
        self.contexts.append(ctx)
        self.open += 1
        try:
            submitted()
            await http_attempt(None)
            msg = await self.step(ctx)
            yield StreamStartEvent(message_id=msg.id)
            yield StreamDoneEvent(message=msg)
        finally:
            self.open -= 1


def runtime(client, **policy):
    return Agent(
        AgentConfig(model=MODEL),
        client,
        ToolExecutor(),
        ActiveToolSet([]),
        ToolContext(Path.cwd()),
        subagents=SubagentPolicy(enabled=True, **policy),
    )


@pytest.mark.asyncio
async def test_disabled_and_configuration(tmp_path):
    from agent_harness.config import load_config

    a, c = setup([answer()], tools=())
    r = await a.run("plain")
    assert r.tree is None and len(c.contexts) == 1 and not c.contexts[0].tools
    with pytest.raises(ValueError):
        async with a.delegation():
            pytest.fail()
    for kw in [
        dict(max_concurrency=0),
        dict(max_subagents_per_run=True),
        dict(child_max_turns=-1),
        dict(child_timeout_seconds=float("nan")),
        dict(max_result_chars=100000),
        dict(max_depth=2),
    ]:
        with pytest.raises(ValidationError):
            SubagentPolicy(**kw)
    path = tmp_path / "settings.toml"
    path.write_text(
        '[providers]\n[models]\n[subagents]\nenabled=true\n[[subagents.roles]]\nname="audit"\nprompt="Review"\ntools=[]'
    )
    assert load_config(path).subagents.roles[0].tools == ()


@pytest.mark.asyncio
async def test_fifo_wait_timeout_and_accounting():
    barrier = asyncio.Event()
    release = asyncio.Event()
    seen = []

    async def step(ctx):
        name = ctx.messages[-1].content[0].text
        seen.append(name)
        if len(seen) == 2:
            barrier.set()
        await release.wait()
        if name == "B":
            await http_attempt(None)
        return answer(name * 20, None if name == "C" else U)

    c = Client(step)
    a = runtime(c, max_concurrency=2, max_subagents_per_run=4, max_result_chars=3)
    async with a.delegation() as m:
        keys = [(await m.spawn(n)).agent_id for n in "ABCD"]
        with pytest.raises(ValueError):
            await m.spawn("over")
        await asyncio.wait_for(barrier.wait(), 3)
        assert seen == ["A", "B"] and c.open == 2
        assert (await m.wait(keys[0], timeout=0.001)).status == Status.RUNNING
        assert (await m.cancel(keys[3])).child_run_id is None
        assert m.list()[2].status == Status.PENDING
        release.set()
        rows = await m.wait_all()
        assert seen == ["A", "B", "C"] and c.open == 0
        assert [v.cost.http for v in rows] == [1, 2, 1, 0]
        assert rows[0].answer == "AAA" and rows[0].truncated
        assert await m.wait(keys[0]) == await m.cancel(keys[0]) == rows[0]
        assert await m.wait_all() == rows
        t = m.summary()
        assert (
            t.total is None
            and t.known.input_tokens == 26
            and t.known.reasoning_tokens == 4
        )
        assert t.missing == 1 and t.http == 4 and t.calls == 3 and t.peak == 2
    async with a.delegation() as other:
        for action in (other.wait, other.cancel):
            with pytest.raises(ValueError):
                await action(keys[0])
        with pytest.raises(ValueError):
            await m.spawn("stale")


@pytest.mark.asyncio
async def test_sibling_failure_timeout_and_cancel():
    started = asyncio.Event()

    async def step(ctx):
        text = ctx.messages[-1].content[0].text
        if text == "bad":
            raise ModelRequestError("private exception")
        if text != "good":
            started.set()
            await asyncio.Event().wait()
        return answer()

    c = Client(step)
    async with runtime(
        c, child_timeout_seconds=0.15, max_concurrency=4
    ).delegation() as m:
        for n in ("cancel", "bad", "good", "timeout"):
            await m.spawn(n)
        await asyncio.wait_for(started.wait(), 2)
        key = m.list()[0].agent_id
        await asyncio.gather(m.cancel(key), m.cancel(key))
        rows = await asyncio.wait_for(m.wait_all(), 3)
        assert [v.status for v in rows] == [
            "cancelled",
            "failed",
            "completed",
            "timeout",
        ]
        assert "private exception" not in str(rows)
        assert m.summary().missing == 3 and not c.open


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["early", "error", "cancel", "caller", "turn_limit"])
async def test_structured_exit(end):
    entered = asyncio.Event()
    cleaned = asyncio.Event()

    async def step(ctx):
        if not parent(ctx):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                cleaned.set()
        if not ids(ctx):
            return batch(spawn("first"), spawn("second"), usage=U)
        await entered.wait()
        if end == "early":
            return answer()
        if end == "error":
            raise ModelRequestError("failure")
        if end == "turn_limit":
            return batch(call("unknown"), usage=U)
        return batch(call("wait", "wait_agents", dict(agent_ids=ids(ctx))), usage=U)

    c = Client(step)
    a = runtime(c, max_concurrency=1)
    if end == "turn_limit":
        a.set_config(AgentConfig(model=MODEL, max_turns=2))
    events = []
    run = asyncio.create_task(a.run("go", on_progress=events.append))
    await asyncio.wait_for(entered.wait(), 3)
    if end in ("cancel", "caller"):
        if end == "cancel":
            assert a.cancel()
        else:
            run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run
    else:
        await run
    assert cleaned.is_set() and not c.open and not a.is_running
    assert isinstance(events[-1], RunEnd)
    tree = events[-1].result.tree
    assert [v.status for v in tree.children] == ["cancelled", "cancelled"]
    assert not tree.children[1].started and tree.children[1].cost.calls == 0
    assert all(not v.collected for v in tree.children)
    assert tree.children[0].cost.missing == 1
    assert not any(t.get_name().startswith("subagent-") for t in asyncio.all_tasks())


@pytest.mark.asyncio
async def test_spawn_commit_failure_and_denied_call(tmp_path, monkeypatch):
    a, c = setup([batch(spawn())], tools=(), subagents=ON)
    s = AgentSession(
        a, SessionManager(tmp_path / "home", tmp_path), lambda _: MODEL, "unit"
    )
    try:
        orig = s._writer.commit

        def fail(message, *args, **kw):
            if message.role == "agent_tool_result":
                raise PersistenceError("disk")
            return orig(message, *args, **kw)

        monkeypatch.setattr(s._writer, "commit", fail)
        with pytest.raises(PersistenceError):
            await a.run("go")
        v = a.state.last_result.tree.children[0]
        assert not v.started and not v.cost.calls and v.status == "cancelled"
        assert len(c.contexts) == 1 and a.requires_recovery
    finally:
        s.close()


@pytest.mark.asyncio
async def test_session_tree_fork_and_cli(tmp_path):
    for name in ("alpha", "beta"):
        (tmp_path / (name + ".txt")).write_text("CODE=code\nPRIVATE-PAYLOAD")
    home = tmp_path / "home"
    client = Offline()
    a = make_agent(client, MODEL, tmp_path)
    s = AgentSession(a, SessionManager(home, tmp_path), lambda _: MODEL, "unit")
    lines = []
    try:
        sid = s.manager.id
        r = await a.run("go", on_progress=Renderer(lines.append).handle_event)
        assert r.completed and r.tree.peak == 2 and not r.tree.journal_error
        assert (
            sum("Subagent" in line for line in lines) == 6
            and "Tree children=2" in lines[-1]
        )
        assert all(v.collected for v in r.tree.children)
        assert r.tree.calls == 7 and r.model_call_count == 3
        assert "PRIVATE-PAYLOAD" not in s.manager.log.path.read_text("utf8")
        assert s.subagent_history()[0]["children"][0]["status"] == "completed"
    finally:
        s.close()
    a, c = setup(
        [
            batch(
                call(
                    "old", "wait_agents", dict(agent_ids=[r.tree.children[0].agent_id])
                )
            ),
            answer(),
        ],
        tools=(),
        subagents=ON,
    )
    s = AgentSession(
        a, SessionManager(home, tmp_path, session_id=sid), lambda _: MODEL, "unit"
    )
    try:
        assert not c.contexts and len(s.subagent_history()) == 1
        s.command("/tree", s.manager.head)
        result = await a.run("old ID")
        assert result.new_messages[2].message.is_error and not result.tree.children
        s.command("/fork", "")
        assert not s.subagent_history() and len(c.contexts) == 2
    finally:
        s.close()


@pytest.mark.asyncio
async def test_model_cancel_and_event_isolation():
    ready = asyncio.Event()

    async def step(ctx):
        if not parent(ctx):
            ready.set()
            await asyncio.Event().wait()
        if not ids(ctx):
            return batch(spawn(), usage=U)
        await ready.wait()
        if len(ctx.messages) < 5:
            return batch(
                call("kill", "cancel_agent", dict(agent_id=ids(ctx)[0])), usage=U
            )
        return answer()

    a = runtime(Client(step))
    adapter = AgentUIAdapter(a, "unit")
    events = []

    async def render(e, when):
        events.append(e)

    assert not await adapter.submit("go", render)
    assert (
        isinstance(events[-1], RunEnd)
        and events[-1].result.tree.children[0].status == "cancelled"
    )
    assert sum(isinstance(e, RunStart) for e in events) == 1
    assert all(not isinstance(e, ModelProgress) for e in events)
    assert all(
        e.parent_run_id == events[0].run_id
        for e in events
        if isinstance(e, SubagentEvent)
    )
    await adapter.close()
    assert any(
        isinstance(e, SubagentEvent) and e.phase == "TurnStart" and e.turn == 1
        for e in events
    )
    assert not a._listeners


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["block", "approval", "deny", "allow"])
async def test_child_permission_intersection(action):
    used = []

    @tool
    async def inspect_item():
        used.append(1)
        return "done"

    class Policy:
        async def check(self, call, args, context):
            assert context.on_approval is None
            return PermissionDecision(action != "deny")

    def guard(event, context):
        if action == "block":
            return BeforeToolCallResult(ToolCallDecision.BLOCK, "no")
        if action == "approval":
            return BeforeToolCallResult(ToolCallDecision.REQUIRE_APPROVAL, "ask")

    spec = SubagentConfig(name="auditor", prompt="Check", tools=("inspect_item",))
    a, c = setup(
        [batch(call("op", "inspect_item", {})), answer()],
        tools=(inspect_item,),
        subagents=SubagentPolicy(enabled=True, roles=[spec]),
        readonly_tools=(inspect_item,),
        executor=ToolExecutor(Policy()),
    )
    a.register_hook("before_tool_call", guard)
    async with a.delegation() as m:
        key = (await m.spawn("check", role="auditor")).agent_id
        result = await m.wait(key)
        assert result.status == "completed" and result.cost.tools == 1
        assert bool(used) == (action == "allow")
        assert c.contexts[1].messages[-1].is_error == (action != "allow")


@pytest.mark.asyncio
async def test_hidden_disconnected_replaced_and_discovery():
    @tool(exposure="deferred")
    def report():
        """Show the invoice report."""
        return "finished"

    def named(name):
        @tool(name=name)
        def sample():
            return "bad"

        return sample

    original = named("rebound")
    forbidden = [
        named("hidden").with_exposure("hidden"),
        replace(named("offline"), available=lambda: False),
        named("shell"),
        named("write"),
        named("write_memory"),
        original,
        named("disabled"),
    ]
    spec = SubagentConfig(
        name="general",
        prompt="Read",
        tools=["report", *[t.definition.name for t in forbidden]],
    )
    a, c = setup(
        [
            batch(call("s", "search_tools", {"query": "report"})),
            batch(call("r", "report", {})),
            answer(),
            answer(),
        ],
        tools=(report, *forbidden[:-2], named("rebound")),
        readonly_tools=(report, *forbidden),
        subagents=SubagentPolicy(enabled=True, roles=[spec]),
    )
    async with a.delegation() as m:
        for _ in range(2):
            key = (await m.spawn("look")).agent_id
            assert (await m.wait(key)).status == "completed"
    assert [set(d.name for d in ctx.tools) for ctx in c.contexts] == [
        {"search_tools"},
        {"search_tools", "report"},
        {"search_tools", "report"},
        {"search_tools"},
    ]
    assert c.contexts[2].messages[-1].content[0].text == "finished"
    assert not a.exposure_status.loaded


@pytest.mark.asyncio
async def test_limits_no_parent_history_no_recursion(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from agent_harness.memory import MemoryConfig, MemoryManager
    from tests.test_effective_history import user

    memory = MemoryManager(
        workspace=tmp_path,
        actor="user",
        config=MemoryConfig(enabled=True, storage_path=tmp_path / "memory.db"),
    )
    try:
        a, c = setup(
            [batch(spawn())],
            tools=(),
            memory_manager=memory,
            subagents=SubagentPolicy(
                enabled=True, child_max_turns=1, max_context_chars=5, max_task_chars=5
            ),
        )
        a.append_message(user("PARENT ONLY"))
        async with a.delegation() as m:
            for args in (
                dict(task=" "),
                dict(task="123456"),
                dict(task="u", context="123456"),
                dict(task="1", role="admin"),
            ):
                with pytest.raises(ValueError):
                    await m.spawn(**args)
            key = (await m.spawn("data", context="note")).agent_id
            row = await m.wait(key)
            assert row.status == "failed" and row.reason == "max_turns"
            ctx = c.contexts[0]
            assert (
                not ctx.tools
                and not ctx.memory_reference
                and "PARENT ONLY" not in ctx.model_dump_json()
            )
            assert "note" in ctx.model_dump_json() and row.cost.tools == 1
        assert len(a.state.messages) == 1
    finally:
        memory.close()


@pytest.mark.asyncio
async def test_forced_parent_approval_and_bad_parameters(tmp_path):
    suite = Builtins(tmp_path, mode="auto-approve")
    client = Client(lambda ctx: None)
    replies = iter([batch(spawn(model="evil"), spawn("ok")), answer()])

    async def step(ctx):
        return next(replies)

    client.step = step
    a = Agent(
        AgentConfig(model=MODEL),
        client,
        ToolExecutor(suite),
        suite.active(),
        ToolContext(tmp_path),
        subagents=ON,
    )
    a.register_hook(
        "before_tool_call",
        lambda e, c: BeforeToolCallResult(ToolCallDecision.REQUIRE_APPROVAL, "ask"),
    )
    r = await a.run("task")
    assert not r.tree.children and all(x.message.is_error for x in r.new_messages[2:4])


@pytest.mark.asyncio
async def test_late_cancel_and_committed_usage():
    async def step(ctx):
        if parent(ctx):
            if not ids(ctx):
                return batch(spawn(), usage=U)
            await asyncio.Event().wait()
        return answer()

    a = runtime(Client(step))

    def cancel(e):
        if isinstance(e, SubagentEvent) and e.kind == "progress" and e.calls == 1:
            a.cancel()

    async with asyncio.timeout(3):
        with pytest.raises(asyncio.CancelledError):
            await a.run("start", on_progress=cancel)
    tree = a.state.last_result.tree
    assert tree.children[0].status == "cancelled" and tree.children[0].cost.main == U
    assert tree.known.input_tokens == 26 and tree.missing == 1


@pytest.mark.asyncio
async def test_cancel_before_scheduling_and_after_committed_terminal():
    a, c = setup([batch(spawn())], tools=(), subagents=ON)

    def early(e):
        if isinstance(e, MessageCommitted) and e.message.role == "agent_tool_result":
            a.cancel()

    with pytest.raises(asyncio.CancelledError):
        await a.run("go", on_progress=early)
    assert not a.state.last_result.tree.children[0].started and len(c.contexts) == 1
    a, c = setup([answer()], tools=(), subagents=ON)
    async with a.delegation() as m:
        key = (await m.spawn("ok")).agent_id
        finished = await m.wait(key)
        assert finished.status == "completed" and await m.cancel(key) == finished


@pytest.mark.asyncio
async def test_journal_is_diagnostic_only(tmp_path):
    from agent_harness.subagents.journal import read_history, save
    from agent_harness.subagents.types import SubagentResult

    path = tmp_path / "history"
    save(path, "old", [SubagentResult("opaque", "old", "general", 1)])
    assert read_history(path)[0]["children"][0]["status"] == "interrupted"
    path.write_text("invalid")
    with pytest.raises(OSError):
        read_history(path)


@pytest.mark.asyncio
async def test_child_summary_breakdown():
    @tool
    async def fetch():
        return "payload " * 180

    calls = iter(
        [batch(call(str(i), "fetch", {}), usage=U) for i in range(4)] + [answer()]
    )

    async def step(ctx):
        return next(calls)

    client = Client(step)

    async def complete(model, ctx, opts):
        submitted()
        await http_attempt(None)
        return answer("condensed", Usage(input_tokens=5, output_tokens=2))

    client.complete = complete
    spec = SubagentConfig(name="general", prompt="read", tools=["fetch"])
    cfg = AgentConfig(
        model=MODEL.model_copy(update={"context_window": 10000}),
        context=ContextPolicy(
            safety_margin=8250, summary_tokens=100, keep_recent_tokens=1
        ),
        request_options=RequestOptions(max_tokens=100),
    )
    a = Agent(
        cfg,
        client,
        ToolExecutor(),
        ActiveToolSet([fetch]),
        ToolContext(Path.cwd()),
        subagents=SubagentPolicy(enabled=True, roles=[spec]),
        readonly_tools=(fetch,),
    )
    async with a.delegation() as m:
        v = await m.wait((await m.spawn("go")).agent_id)
        assert v.status == "completed" and v.cost.summary_calls >= 1
        assert v.cost.summary.input_tokens == 5 * v.cost.summary_calls
        assert (
            v.cost.main.input_tokens == 65 and v.cost.http == 5 + v.cost.summary_calls
        )
        assert not a.last_compaction and not a.state.messages
        assert m.summary().total.input_tokens == 65 + 5 * v.cost.summary_calls


@pytest.mark.asyncio
@pytest.mark.parametrize("alias", ["a", "c", "r"])
async def test_child_wire_usage(alias, wire, tmp_path):
    from tests.test_phase156 import answer as terminal

    if alias == "a":
        pytest.importorskip("anthropic")
    client, q, sent = wire
    q.append(terminal(alias))
    a = make_agent(client, client.config.models[alias], tmp_path)
    async with a.delegation() as m:
        v = await m.wait((await m.spawn("read")).agent_id)
        assert (
            v.status == "completed"
            and v.cost.http == len(sent) == 1
            and not v.cost.missing
        )
        assert v.cost.main.input_tokens == (21 if alias == "a" else 9)
        assert "spawn_agent" not in str(sent)


@pytest.mark.asyncio
async def test_textual_child_rows(tmp_path):
    pytest.importorskip("textual")
    from tests.test_tui import app_for, send

    for n in ("alpha", "beta"):
        (tmp_path / (n + ".txt")).write_text("CODE=1234")
    app = app_for(make_agent(Offline(), MODEL, tmp_path))
    async with app.run_test(size=(124, 44)) as pilot:
        await send(app, pilot)
        notes = " ".join(str(n.render()) for n in app.query(".note"))
        assert all(
            s in notes
            for s in (
                "researcher pending",
                "researcher running",
                "researcher completed",
                "Tree children=2",
            )
        )


@pytest.mark.asyncio
async def test_cancel_waiter_and_sync_read_drain():
    import threading

    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    finished = threading.Event()

    @tool
    def lookup():
        loop.call_soon_threadsafe(started.set)
        release.wait(timeout=3)
        finished.set()
        return "output"

    a, c = setup(
        [batch(call("q", "lookup", {}))],
        tools=[lookup],
        readonly_tools=[lookup],
        subagents=SubagentPolicy(
            enabled=True,
            roles=[SubagentConfig(name="general", tools=["lookup"], prompt="read")],
        ),
    )
    async with a.delegation() as m:
        key = (await m.spawn("q")).agent_id
        await asyncio.wait_for(started.wait(), 3)
        waiter = asyncio.create_task(m.wait(key))
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        stopper = asyncio.create_task(m.cancel(key))
        await asyncio.sleep(0)
        assert not stopper.done() and m.get(key).status == "running"
        release.set()
        assert (await stopper).status == "cancelled" and finished.is_set()


@pytest.mark.asyncio
async def test_tool_timeout_does_not_abort_wait():
    async def step(ctx):
        if not parent(ctx):
            await asyncio.Event().wait()
        if not ids(ctx):
            return batch(spawn())
        if ctx.messages[-1].tool_name == "spawn_agent":
            return batch(
                call("w", "wait_agents", dict(agent_ids=ids(ctx), timeout=3.0))
            )
        assert json.loads(ctx.messages[-1].content[0].text)[0]["status"] == "running"
        return answer()

    a = runtime(Client(step))
    a.set_config(AgentConfig(model=MODEL, tool_timeout=0.35))
    r = await a.run("try")
    assert (
        r.completed
        and not r.tree.children[0].collected
        and r.tree.children[0].status == "cancelled"
    )


@pytest.mark.asyncio
async def test_mcp_binding_requires_parent_policy(tmp_path, monkeypatch):
    import tempfile

    pytest.importorskip("mcp")
    from agent_harness.tools.approval import ApprovalBroker
    from tests.test_mcp_integration import MULT, demo

    monkeypatch.chdir(tmp_path)
    with tempfile.TemporaryDirectory(prefix="harness-demo-") as folder:
        async with demo(Path(folder)) as manager:
            bound = next(t for t in manager.get_tools() if t.definition.name == MULT)
            spec = SubagentConfig(name="general", tools=[MULT], prompt="calculate")
            for mode in ("ask", "auto-approve"):
                suite = Builtins(tmp_path, broker=ApprovalBroker(timeout=1), mode=mode)
                suite.mcp = manager
                a, c = setup(
                    [batch(call("multiply", MULT, {"a": 3, "b": 5})), answer()],
                    tools=[bound],
                    readonly_tools=(bound,),
                    executor=ToolExecutor(suite),
                    subagents=SubagentPolicy(enabled=True, roles=[spec]),
                )
                async with a.delegation() as m:
                    row = await m.wait((await m.spawn("check")).agent_id)
                    assert row.status == "completed"
                    msg = c.contexts[-1].messages[-1]
                    assert msg.is_error == (mode == "ask")
                    assert ("Interactive" if mode == "ask" else "15") in msg.content[
                        0
                    ].text


@pytest.mark.asyncio
async def test_parent_deferred_state_not_inherited():
    @tool(exposure="deferred")
    def tax():
        """Tax codes"""
        return "ok"

    steps = iter(
        [batch(call("find", "search_tools", dict(query="tax"))), batch(spawn())]
    )
    observed = []

    async def respond(ctx):
        names = {t.name for t in ctx.tools}
        observed.append(names)
        if not parent(ctx):
            assert "tax" not in names and "search_tools" in names
            return answer()
        if not ids(ctx):
            return next(steps)
        if ctx.messages[-1].tool_name == "spawn_agent":
            return batch(call("wait", "wait_agents", dict(agent_ids=ids(ctx))))
        return answer()

    role = SubagentConfig(name="general", prompt="review", tools=["tax"])
    a = Agent(
        AgentConfig(model=MODEL),
        Client(respond),
        ToolExecutor(),
        ActiveToolSet([tax]),
        ToolContext(Path.cwd()),
        subagents=SubagentPolicy(enabled=True, roles=[role]),
        readonly_tools=(tax,),
    )
    r = await a.run("go")
    assert (
        "tax" in observed[1]
        and r.tree.children[0].status == "completed"
        and r.tree.children[0].collected
    )


@pytest.mark.asyncio
async def test_diagnostic_write_failure_is_observable(tmp_path, monkeypatch):
    from agent_harness.subagents import journal

    def fail(*args):
        raise OSError("unavailable")

    monkeypatch.setattr(journal, "save", fail)
    a, c = setup([batch(spawn())], tools=(), turns=1, subagents=ON)
    s = AgentSession(
        a, SessionManager(tmp_path / "home", tmp_path), lambda _: MODEL, "unit"
    )
    try:
        r = await a.run("go")
        assert (
            r.tree.journal_error
            and r.stop_reason == "max_turns"
            and r.tree.children[0].status == "cancelled"
        )
        assert len(c.contexts) == 1
    finally:
        s.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", ["cancel", "timeout", "parent_end"])
async def test_sync_slot_held_until_exit(cause, monkeypatch):
    """Cancellation is a signal, not proof that the worker thread has stopped."""
    import threading

    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    cancelling = asyncio.Event()
    exited = threading.Event()
    release = threading.Event()
    events = []
    order = []

    @tool
    def inspect_data():
        loop.call_soon_threadsafe(entered.set)
        if release.wait(timeout=8):
            order.append("exit")
        exited.set()
        return "done"

    original = Agent.cancel

    def observe_cancel(self):
        accepted = original(self)
        if accepted and self is not agent:
            cancelling.set()
        return accepted

    monkeypatch.setattr(Agent, "cancel", observe_cancel)

    async def step(ctx):
        if parent(ctx):
            if not ids(ctx):
                return batch(spawn("first"), spawn("second"), usage=U)
            await entered.wait()
            return answer()
        if ctx.messages[-1].content[0].text == "first":
            return batch(call("read", "inspect_data", {}), usage=U)
        order.append("next")
        return answer()

    client = Client(step)
    policy = SubagentPolicy(
        enabled=True,
        max_concurrency=1,
        child_timeout_seconds=0.4 if cause == "timeout" else 5,
        roles=[
            SubagentConfig(name="general", prompt="Inspect", tools=["inspect_data"])
        ],
    )
    agent = Agent(
        AgentConfig(model=MODEL),
        client,
        ToolExecutor(),
        ActiveToolSet([inspect_data]),
        ToolContext(Path.cwd()),
        subagents=policy,
        readonly_tools=(inspect_data,),
    )
    agent.subscribe(events.append)
    async with asyncio.timeout(12):
        if cause == "parent_end":
            run = asyncio.create_task(agent.run("check both"))
            try:
                await cancelling.wait()
                assert not run.done() and not exited.is_set()
                assert not any(isinstance(e, RunEnd) for e in events)
            finally:
                release.set()
            result = await run
            tree = result.tree
            assert isinstance(events[-1], RunEnd) and events[-1].result.tree == tree
            assert result.usage.input_tokens == 26 and tree.total.input_tokens == 39
            assert tree.calls == tree.http == 3 and tree.total.cached_input_tokens == 9
            assert (
                tree.total.reasoning_tokens == 6
                and tree.total.cache_creation_input_tokens == 3
            )
            assert (
                tree.children[1].child_run_id is None and not tree.children[0].collected
            )
            assert order == ["exit"]
        else:
            async with agent.delegation() as m:
                first = await m.spawn("first")
                second = await m.spawn("second")
                try:
                    await entered.wait()
                    if cause == "timeout":
                        await cancelling.wait()
                    stops = [
                        asyncio.create_task(m.cancel(first.agent_id)) for _ in range(2)
                    ]
                    await cancelling.wait()
                    await asyncio.sleep(0)
                    assert all(not s.done() for s in stops)
                    assert m.get(first.agent_id).status == "running"
                    assert m.get(second.agent_id).status == "pending"
                    assert len(client.contexts) == 1 and not exited.is_set()
                finally:
                    release.set()
                assert (await stops[0]) == (await stops[1])
                rows = await m.wait_all()
                assert rows[0].status == (
                    "timeout" if cause == "timeout" else "cancelled"
                )
                if cause == "timeout":
                    assert (
                        rows[0].execution_seconds >= policy.child_timeout_seconds * 0.9
                    )
                assert (
                    rows[1].status == "completed" and rows[1].started >= rows[0].ended
                )
                assert order == ["exit", "next"]
            tree = m.summary()
        assert tree.peak == 1 and exited.is_set() and not client.open
        assert tree.children[0].cost.main == U and not tree.missing
        for v in tree.children:
            assert (
                sum(
                    isinstance(e, SubagentEvent)
                    and e.agent_id == v.agent_id
                    and e.kind == v.status.value
                    for e in events
                )
                == 1
            )


@pytest.mark.asyncio
async def test_terminal_sidecar_failure_never_replays(tmp_path, monkeypatch):
    from agent_harness.subagents import journal

    async def step(ctx):
        if not parent(ctx):
            return answer()
        if not ids(ctx):
            return batch(spawn(), usage=U)
        if ctx.messages[-1].tool_name == "spawn_agent":
            return batch(
                call("collect", "wait_agents", dict(agent_ids=ids(ctx))), usage=U
            )
        return answer()

    original = journal.save

    def fail_terminal(path, run_id, views):
        if views[0].ended:
            raise OSError("terminal sidecar write")
        original(path, run_id, views)

    monkeypatch.setattr(journal, "save", fail_terminal)
    c = Client(step)
    a = runtime(c)
    s = AgentSession(
        a, SessionManager(tmp_path / "home", tmp_path), lambda _: MODEL, "unit"
    )
    events = []
    try:
        sid = s.manager.id
        result = await a.run("go", on_progress=events.append)
        assert result.completed and result.tree.journal_error and result.tree.calls == 4
        assert result.tree.children[0].status == "completed"
        committed = next(
            i
            for i, e in enumerate(events)
            if isinstance(e, MessageCommitted)
            and e.message.role == "agent_tool_result"
            and e.message.message.tool_name == "spawn_agent"
        )
        started = next(
            i
            for i, e in enumerate(events)
            if isinstance(e, SubagentEvent) and e.kind == "started"
        )
        assert committed < started
    finally:
        s.close()
    reopened = AgentSession(
        runtime(c),
        SessionManager(tmp_path / "home", tmp_path, session_id=sid),
        lambda _: MODEL,
        "unit",
    )
    try:
        assert reopened.subagent_history()[0]["children"][0]["status"] == "interrupted"
        assert not reopened.agent.is_running and len(c.contexts) == 4
    finally:
        reopened.close()


@pytest.mark.asyncio
async def test_failure_preserves_partial_cost_and_denies_unbound_external():
    used = []

    @tool
    async def advisory():
        """Read only according to the server."""
        used.append(1)
        return "unexpected"

    external = replace(advisory, external_source="MCP local", source="mcp")

    @tool
    async def check_binding(context: ToolContext):
        used.append(context.approved_state)
        return "ok"

    role = SubagentConfig(
        name="general", prompt="review", tools=["advisory", "check_binding"]
    )

    async def step(ctx):
        if ctx.messages[-1].role == "user":
            return batch(
                call("one", "advisory", {}), call("two", "check_binding", {}), usage=U
            )
        raise ModelRequestError("offline failure")

    client = Client(step)
    agent = Agent(
        AgentConfig(model=MODEL),
        client,
        ToolExecutor(),
        ActiveToolSet([external, check_binding]),
        ToolContext(Path.cwd(), approved_state=("prior",)),
        readonly_tools=[check_binding],
        subagents=SubagentPolicy(enabled=True, roles=[role]),
    )
    async with agent.delegation() as m:
        key = (await m.spawn("inspect")).agent_id
        row = await m.wait(key)
        assert row.status == "failed" and row.reason == "model_error"
        assert used == [None]
        assert all(
            {t.name for t in ctx.tools} == {"check_binding"} for ctx in client.contexts
        )
        assert client.contexts[-1].messages[-2].is_error
        assert row.cost.requests[0].usage == U and row.cost.requests[1].usage is None
        assert await m.wait(key) == row
        tree = m.summary()
        assert tree.known == U and tree.total is None and tree.missing == 1
        assert tree.http == tree.calls == 2
