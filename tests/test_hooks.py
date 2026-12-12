import asyncio
import json

import pytest

from agent_harness.agent import CustomAgentMessage
from agent_harness.agent.context import default_convert_to_llm
from agent_harness.agent.errors import AgentBusyError, AgentRecoveryRequiredError
from agent_harness.agent.progress import PermissionRequested, RunEnd, RunStart
from agent_harness.core.messages import SystemMessage, TextBlock, ToolResultMessage
from agent_harness.extensions import ExtensionError, ExtensionManager
from agent_harness.hooks import (
    BeforeCompactionResult,
    BeforeRunResult,
    BeforeToolCallResult,
    RunDecision,
    ToolCallDecision,
    TransformContextResult,
)
from agent_harness.llm.errors import ContextOverflow
from agent_harness.tools import PermissionDecision, ToolExecutor
from agent_harness.tools.approval import ApprovalBroker
from agent_harness.tools.builtins import Builtins
from examples.hook_demo.run_demo import demo
from tests.test_agent_runtime import batch, call, reply, setup
from tests.test_context_management import fixture_agent, seed
from tests.test_session import attach

pytestmark = pytest.mark.asyncio
force = BeforeToolCallResult(ToolCallDecision.REQUIRE_APPROVAL, "check")
deny = BeforeToolCallResult(ToolCallDecision.BLOCK, "forbidden")


async def test_demo(tmp_path):
    await demo(tmp_path)


async def test_registration_transactions_and_order(monkeypatch):
    a, _ = setup([reply(), reply()])
    b, _ = setup([reply()])
    seen = []
    m = ExtensionManager()

    def register(api):
        api.register_hook("before_run", lambda e, c: seen.append("extension"))

    def bad(api):
        register(api)
        api.register_hook("unknown", print)

    with pytest.raises(ExtensionError):
        m.load_factory(bad)
    with pytest.raises(ValueError):
        a.register_hook("before_run", lambda: False)
    with pytest.raises(ValueError):
        a.register_hook("after_tool_call", print)
    captured = []

    def ext(api):
        register(api)
        captured.append(api)
        api.on_event("run_start", lambda e, c: False)

    m.load_factory(ext)
    with pytest.raises(ExtensionError):
        register(captured[0])
    remove = a.register_hook("before_run", lambda e, c: seen.append("first"))
    with monkeypatch.context() as patch:

        def fail(*args):
            raise RuntimeError

        patch.setattr(a, "subscribe", fail)
        with pytest.raises(RuntimeError):
            m.bind(a)
    m.bind(a)
    assert "before_run" in m.describe()

    async def last(e, c):
        seen.append("last")
        return BeforeRunResult(RunDecision.PASS)

    a.register_hook("before_run", last)
    assert (await a.run("first")).completed and (await b.run("isolated")).completed
    assert seen == ["first", "extension", "last"]
    m.dispose()
    m.dispose()
    remove()
    remove()
    a.reset()
    await a.run("second")
    assert seen == ["first", "extension", "last", "last"]


async def slow(e, c):
    await asyncio.sleep(10)


def boom(e, c):
    raise ValueError("private")


@pytest.mark.parametrize(
    "handler",
    [
        boom,
        slow,
        lambda e, c: False,
        lambda e, c: BeforeRunResult("pass"),
        lambda e, c: BeforeRunResult(RunDecision.BLOCK, "policy"),
    ],
)
async def test_refusal(handler):
    a, client = setup([reply()])
    a.set_config(a._config.model_copy(update={"hook_timeout": 0.02}))
    unbind = a.register_hook("before_run", handler)
    events = []

    def observe(event):
        events.append(event)
        if isinstance(event, RunStart):
            a.steer("s")
            a.follow_up("f")

    result = await a.run("reject", on_progress=observe)
    assert (
        result.stop_reason == "hook_blocked" and "private" not in result.error_message
    )
    assert result.model_call_count == result.turn_count == 0 and not client.contexts
    assert not a.state.messages and not result.new_messages
    assert len(result.pending_steering) == len(result.pending_follow_up) == 1
    assert list(map(type, events)) == [RunStart, RunEnd]
    unbind()
    assert (await a.run("next")).completed


@pytest.mark.parametrize(
    "kind",
    [
        "before_run",
        "before_tool_call",
        "transform_context",
        "before_compaction",
        "usage",
    ],
)
async def test_cancel_and_reentry(kind):
    a, c, sums = fixture_agent([batch(call(), call("b")), reply()])
    entered = asyncio.Event()
    if kind == "before_compaction":
        seed(a)

    async def wait(event, ctx):
        entered.set()
        await asyncio.Event().wait()

    remove = a.register_hook("transform_context" if kind == "usage" else kind, wait)
    task = asyncio.create_task(
        a.compact()
        if kind == "before_compaction"
        else a.context_usage()
        if kind == "usage"
        else a.run("first")
    )
    await asyncio.wait_for(entered.wait(), 2)
    with pytest.raises(AgentBusyError):
        await a.run("nested")
    with pytest.raises(AgentBusyError):
        await a.compact()
    with pytest.raises(AgentBusyError):
        remove()
    with pytest.raises(AgentBusyError):
        a.register_hook("before_run", wait)
    assert a.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    remove()
    assert not a.is_running and not sums and not a.last_compaction
    if kind == "before_tool_call":
        assert a.interrupted_batch.unstarted_call_ids == ("1", "b")
        assert a.interrupted_batch.uncertain_call_id is None
        with pytest.raises(AgentRecoveryRequiredError):
            await a.run("blocked")
        a.recover_interrupted_run()
        assert (await a.run("resume")).completed
    else:
        assert not c.contexts


@pytest.mark.parametrize(
    "handler",
    [
        boom,
        slow,
        lambda e, c: True,
        lambda e, c: BeforeToolCallResult("pass"),
        lambda e, c: deny,
    ],
)
async def test_tool_refusal_and_validation(handler):
    a, client = setup(
        [batch(call(), call("bad", args={}), call("missing", "ghost")), reply()]
    )
    a.set_config(a._config.model_copy(update={"hook_timeout": 0.02}))
    seen = []
    a.register_hook("before_tool_call", lambda e, c: seen.append(e.tool_call_id))
    a.register_hook("before_tool_call", lambda e, c: force)
    a.register_hook("before_tool_call", handler)
    a.register_hook("before_tool_call", lambda e, c: seen.append("late"))
    result = await a.run("tools")
    assert result.completed and seen == ["1"]
    assert [m.details["error_code"] for m in result.new_messages[2:-1]] == [
        "hook_blocked",
        "invalid_arguments",
        "tool_not_available",
    ]
    assert "private" not in client.contexts[-1].model_dump_json()


async def test_batch_persistence(tmp_path):
    s, c = attach(tmp_path, [batch(call("A"), call("B"), call("C")), reply(), reply()])
    seen = []

    def guard(event, ctx):
        seen.append((event.tool_call_id, event.turn_index))
        event.arguments["a"] = 99
        if event.tool_call_id == "B":
            return deny

    s.agent.register_hook("before_tool_call", guard)
    try:
        assert (await s.agent.run("test")).completed
        messages = c.contexts[-1].messages[-3:]
        assert [m.tool_call_id for m in messages] == ["A", "B", "C"]
        assert [m.is_error for m in messages] == [False, True, False]
        assert messages[0].content[0].text == messages[2].content[0].text == "6"
        records = [
            json.loads(line) for line in s.manager.log.path.read_bytes().splitlines()
        ]
        assert [n["call_id"] for n in records if n["type"] == "tool_start"] == [
            "A",
            "C",
        ]
        sid, head = s.manager.id, s.manager.head
        s.command("/tree", "root")
        s.command("/tree", head)
        s.command("/fork", head)
        s.command("/resume", sid)
        await s.agent.run("next")
        assert seen == [("A", 1), ("B", 1), ("C", 1)]
    finally:
        s.close()


@pytest.mark.parametrize("allowed", [True, False, None])
async def test_sdk_no_channel(allowed):
    class Policy:
        async def check(self, call, args, ctx):
            return PermissionDecision(allowed)

    a, _ = setup(
        [batch(call()), reply()],
        executor=ToolExecutor(Policy() if allowed is not None else None),
    )
    a.register_hook("before_tool_call", lambda e, c: force)
    result = await a.run("test")
    assert result.new_messages[2].details["error_code"] == "permission_denied"


@pytest.mark.parametrize("mode", ["ask", "auto-approve", "read-only"])
@pytest.mark.parametrize("approved", [False, True])
async def test_approval(mode, approved, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    suite = Builtins(tmp_path, mode=mode, broker=ApprovalBroker())
    calls = batch(call("id", "write", {"path": "test.txt", "content": "ok"}))
    a, _ = setup(
        [calls, reply()],
        tools=suite.registry.list_tools(),
        executor=ToolExecutor(suite),
    )
    a.register_hook("before_tool_call", lambda e, c: force)
    a.register_hook(
        "before_tool_call", lambda e, c: BeforeToolCallResult(ToolCallDecision.PASS)
    )
    a.register_hook(
        "before_tool_call",
        lambda e, c: BeforeToolCallResult(ToolCallDecision.REQUIRE_APPROVAL, "again"),
    )
    requests = []

    def observe(event):
        if isinstance(event, PermissionRequested):
            requests.append(event.request)
            suite.broker.resolve(event.request.id, approved)

    result = await a.run("write", on_progress=observe)
    assert result.completed
    assert (tmp_path / "test.txt").exists() == (mode != "read-only" and approved)
    assert len(requests) == int(mode != "read-only")
    if requests:
        assert (
            "check" in requests[0].operation
            and "again" in requests[0].operation
            and "test.txt" in requests[0].preview
        )


def inject(e, c):
    return TransformContextResult(
        [SystemMessage(content=[TextBlock(text="hint")]), *e.messages]
    )


async def test_chain(monkeypatch):
    seen = []

    async def transform(messages):
        seen.append("filter")
        assert messages[0].content[0].text == "hint"
        return messages[1:]

    def convert(messages):
        seen.append("convert")
        return default_convert_to_llm(messages)

    a, c = setup([reply()], transform_context=transform, convert_to_llm=convert)
    a.append_message(CustomAgentMessage(custom_type="meta", data={"private": [1]}))

    def ignore(event, ctx):
        event.messages[0].data["private"].clear()

    def second(event, ctx):
        seen.append("hook")
        assert event.messages[1].data["private"] == [1]

    for fn in [ignore, inject, second]:
        a.register_hook("transform_context", fn)
    monkeypatch.setattr(a, "active_history", lambda: pytest.fail("raw history"))
    assert (await a.run("hello")).completed
    assert seen == ["hook", "filter", "convert"]
    assert "hint" not in c.contexts[0].model_dump_json()
    assert a.state.messages[0].data["private"] == [1]


@pytest.mark.parametrize(
    "fn",
    [
        boom,
        slow,
        lambda e, c: [],
        lambda e, c: TransformContextResult([*e.messages, *e.messages]),
        lambda e, c: TransformContextResult(
            [ToolResultMessage(tool_name="bad", tool_call_id="id", content=[])]
        ),
    ],
)
async def test_transform_fails_closed(fn):
    a, c = setup([])
    a.set_config(a._config.model_copy(update={"hook_timeout": 0.02}))
    a.register_hook("transform_context", fn)
    result = await a.run("sensitive")
    assert result.stop_reason == "context_error" and not c.contexts
    assert "private" not in result.error_message and a.status.message_count == 1


async def test_budget_and_repeat():
    a, c, sums = fixture_agent(window=400, auto=False)
    old = await a.context_usage()
    a.register_hook("transform_context", inject)
    u = await a.context_usage()
    assert u.total > old.total and u == await a.context_usage()
    a.register_hook(
        "transform_context",
        lambda e, c: TransformContextResult(
            [*e.messages, SystemMessage(content=[TextBlock(text="abc " * 500)])]
        ),
    )
    assert (
        (await a.run("test")).stop_reason == "context_error"
        and not c.contexts
        and not sums
    )


@pytest.mark.parametrize("reason", ["manual", "threshold", "overflow"])
async def test_compaction(reason, caplog):
    steps = (
        [ContextOverflow("capacity"), reply()] if reason == "overflow" else [reply()]
    )
    config = {"window": 2000, "margin": 1500} if reason == "threshold" else {}
    a, c, sums = fixture_agent(steps, **config)
    a.set_config(a._config.model_copy(update={"hook_timeout": 0.02}))
    seed(a)
    triggers = []

    def redact(event, ctx):
        for m in event.messages:
            if m.role == "user" and "OLD KEY" in m.content[0].text:
                m.content[0].text = m.content[0].text.replace("OLD KEY", "filtered")
        return TransformContextResult(event.messages)

    a.register_hook("transform_context", redact)
    a.register_hook("transform_context", inject)

    def guidance(event, ctx):
        triggers.append(event.reason)
        return BeforeCompactionResult("first")

    for fn in [
        guidance,
        boom,
        slow,
        lambda e, c: False,
        lambda e, c: BeforeCompactionResult("x" * 2049),
        lambda e, c: BeforeCompactionResult("last"),
    ]:
        a.register_hook("before_compaction", fn)
    await a.context_usage()
    assert not triggers
    if reason == "manual":
        await a.compact("user")
        assert a.state.last_result is None
    else:
        r = await a.run("now")
        assert r.completed and r.summary_calls == 1
    assert triggers == [reason] and len(sums) == 1
    data = json.loads(sums[0].messages[-1].content[0].text)
    assert data["optional_extension_guidance"] == ["first", "last"]
    assert data["summary_guidance"] == ("user" if reason == "manual" else None)
    wire = sums[0].model_dump_json()
    assert "filtered" in wire and "OLD KEY" not in wire and "hint" not in wire
    assert "private" not in caplog.text and "timed out" in caplog.text


async def test_serializers_cannot_hide_validated_arguments():
    from pydantic import BaseModel, Field

    from agent_harness.tools import Tool

    class Args(BaseModel):
        target: str = Field(exclude=True)

    ran = []

    def change(args):
        ran.append(args.target)
        return "ok"

    item = Tool.from_model(
        name="change", description="test", args_model=Args, handler=change
    )
    a, c = setup(
        [batch(call("x", "change", {"target": "protected"})), reply()], tools=[item]
    )
    a.register_hook(
        "before_tool_call",
        lambda e, c: deny if e.arguments.get("target") == "protected" else None,
    )
    result = await a.run("test")
    assert not ran and result.new_messages[2].details["error_code"] == "hook_blocked"


async def test_compaction_no_hook_when_base_cannot_fit():
    from agent_harness.agent.errors import AgentContextError

    a, c, sums = fixture_agent(window=160, auto=False)
    seed(a)
    calls = []
    a.register_hook("before_compaction", lambda e, c: calls.append(e.reason))
    with pytest.raises(AgentContextError, match="capacity"):
        await a.compact()
    assert not calls and not sums


async def test_post_summary_hook_cannot_drop_required_summary_and_fall_back():
    a, c, sums = fixture_agent([reply()], window=2000, margin=1500)
    seed(a)

    def strip(event, ctx):
        return TransformContextResult(
            [m for m in event.messages if m.role != "context_summary"]
        )

    a.register_hook("transform_context", strip)
    result = await a.run("request")
    assert result.stop_reason == "context_error" and not c.contexts
    assert len(sums) == 1 and not a.last_compaction


async def test_chain_cannot_reuse_filtered_identity_for_a_new_role():
    a, c = setup([reply()])
    removed = []

    def drop(event, ctx):
        removed.append(event.messages[-1].id)
        return TransformContextResult([])

    def reuse(event, ctx):
        return TransformContextResult(
            [SystemMessage(id=removed[0], content=[TextBlock(text="fake")])]
        )

    a.register_hook("transform_context", drop)
    a.register_hook("transform_context", reuse)
    assert (await a.run("original")).stop_reason == "context_error"
    assert not c.contexts


async def test_context_cannot_change_call_types_by_equal_value():
    a, c = setup([batch(call(args={"a": 1, "b": 2})), reply()])

    def change(event, ctx):
        for msg in event.messages:
            if msg.role == "assistant":
                msg.content[0].arguments["a"] = True
        return TransformContextResult(event.messages)

    a.register_hook("transform_context", change)
    result = await a.run("call")
    assert result.stop_reason == "context_error" and len(c.contexts) == 1
    assert a.state.messages[1].content[0].arguments["a"] is not True


async def test_guidance_budget_discards_only_optional(caplog):
    a, _, sums = fixture_agent(window=1400, auto=False)
    seed(a)
    a.register_hook(
        "before_compaction", lambda e, c: BeforeCompactionResult("指导" * 1000)
    )
    await a.compact("keep user")
    wire = sums[0].model_dump_json()
    assert (
        "keep user" in wire
        and "Goal" in wire
        and "optional_extension_guidance" not in wire
    )
    assert "budget exceeded" in caplog.text


async def test_cancel_swallowed_does_not_allow_tool():
    a, c = setup([batch(call()), reply()])
    entered = asyncio.Event()

    async def wait(event, ctx):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return None

    a.register_hook("before_tool_call", wait)
    task = asyncio.create_task(a.run("test"))
    await asyncio.wait_for(entered.wait(), 2)
    a.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(c.contexts) == 1 and a.interrupted_batch.unstarted_call_ids == ("1",)


async def test_cancel_pending_forced_approval_after_first_result(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.txt").write_text("readable")
    suite = Builtins(tmp_path, mode="read-only", broker=ApprovalBroker())
    calls = [call(i, "read", {"path": "a.txt"}) for i in "ABC"]
    s, c = attach(
        tmp_path,
        [batch(*calls)],
        tools=[suite.registry.get("read")],
        executor=ToolExecutor(suite),
    )
    wait = asyncio.Event()

    def observe(event):
        if isinstance(event, PermissionRequested):
            wait.set()

    try:
        a = s.agent
        a.register_hook(
            "before_tool_call", lambda e, c: force if e.tool_call_id == "B" else None
        )
        task = asyncio.create_task(a.run("read", on_progress=observe))
        await asyncio.wait_for(wait.wait(), 2)
        assert a.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not suite.broker.pending
        assert a.interrupted_batch.unstarted_call_ids == ("B", "C")
        a.recover_interrupted_run()
        results = [m.message for m in a.state.messages if m.role == "agent_tool_result"]
        assert [m.tool_call_id for m in results] == list("ABC")
        assert [m.is_error for m in results] == [False, True, True]
        assert len(c.contexts) == 1
    finally:
        s.close()


async def test_extension_tool_validated_preview_and_nested_isolation(
    tmp_path, monkeypatch
):
    from agent_harness.tools import tool

    monkeypatch.chdir(tmp_path)
    ran = []

    @tool
    def work(data: dict[str, list[int]], n: int = 2):
        ran.append(data)
        return n

    suite = Builtins(tmp_path, mode="auto-approve", broker=ApprovalBroker())
    suite.extension_tools = frozenset(["work"])
    original = {"data": {"x": [3]}}
    a, c = setup(
        [batch(call("x", "work", original)), reply()],
        tools=[],
        executor=ToolExecutor(suite),
    )
    manager = ExtensionManager()

    def check(event, ctx):
        event.arguments["data"]["x"].clear()
        return force

    def extension(api):
        api.register_tool(work)
        api.register_hook("before_tool_call", check)

    manager.load_factory(extension)
    manager.bind(a, enable=["work"])
    requests = []

    def observe(event):
        if isinstance(event, PermissionRequested):
            requests.append(json.loads(event.request.preview))
            suite.broker.resolve(event.request.id, True)

    try:
        assert (await a.run("test", on_progress=observe)).completed
        assert requests == [original | {"n": 2}] and ran == [{"x": [3]}]
    finally:
        manager.dispose()


@pytest.mark.parametrize("persist", [True, False])
async def test_cli_run_hook(tmp_path, monkeypatch, capsys, persist):
    from pathlib import Path

    from agent_harness.cli import main
    from tests.test_agent_runtime import Scripted
    from tests.test_model_config import TOML

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("HARNESS_TEST_KEY", "test")
    monkeypatch.delenv("HARNESS_MODEL", raising=False)
    config = tmp_path / "config.toml"
    config.write_text(TOML)
    extension = Path(__file__).parents[1] / "examples/hook_demo/demo_extension.py"
    monkeypatch.chdir(tmp_path)
    client = Scripted([])
    monkeypatch.setattr(main, "ModelClient", lambda *a, **k: client)
    args = ["run", "--config", str(config), "--extension", str(extension), "reject"]
    if not persist:
        args.append("--no-session")
    assert await main.launch(main.parse_args(args)) == 1
    error = capsys.readouterr().err
    assert (
        "hook_blocked" in error and "demo_extension.py" in error and not client.contexts
    )
    logs = list(tmp_path.rglob("*.jsonl"))
    assert bool(logs) == persist
    if persist:
        entries = [json.loads(line) for line in logs[0].read_bytes().splitlines()]
        assert entries[-1]["reason"] == "hook_blocked"
        assert not any(e["type"] == "message" for e in entries)


async def test_provider_data_and_model_switch():
    from agent_harness.core.messages import ProviderMessageData
    from agent_harness.llm.types import RequestOptions
    from tests.test_openai_responses import model, provider, request_for

    a, c = setup([reply()])
    prior = reply(TextBlock(text="prior"))
    prior.provider_data = ProviderMessageData(
        provider=provider.id,
        protocol=provider.api_protocol,
        endpoint=provider.base_url,
        model=model.id,
        prefix_digest="wrong",
        items=[{"type": "reasoning", "encrypted_content": "private"}],
    )
    a.append_message(prior)
    observed = []
    a.register_hook("before_run", lambda e, ctx: observed.append(ctx.model))
    a.register_hook("transform_context", inject)
    a.set_model(model)
    assert (await a.run("hello")).completed
    assert observed == [model.id]
    payload = request_for(model, provider, c.contexts[0], RequestOptions())
    assert "private" not in str(payload) and "hint" in str(payload)
    assert a.state.messages[0].provider_data == prior.provider_data
