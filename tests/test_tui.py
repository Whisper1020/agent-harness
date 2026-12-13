"""Integration with the real Runtime and local scripted model streams."""

import asyncio
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

pytest.importorskip("textual")
from textual.widgets import Markdown

from agent_harness.agent import Agent, AgentConfig
from agent_harness.agent.progress import MessageCommitted, ModelProgress
from agent_harness.cli.main import launch, parse_args
from agent_harness.core.messages import TextBlock
from agent_harness.extensions import ExtensionManager
from agent_harness.hooks import (
    BeforeRunResult,
    BeforeToolCallResult,
    RunDecision,
    ToolCallDecision,
)
from agent_harness.llm.errors import ModelRequestError
from agent_harness.llm.events import StreamDoneEvent, StreamStartEvent, TextDeltaEvent
from agent_harness.skills import SkillRegistry
from agent_harness.tools import ToolContext, ToolExecutor, tool
from agent_harness.tools.approval import ApprovalBroker
from agent_harness.tools.builtins import Builtins
from agent_harness.tui.adapter import HISTORY_LIMIT, LOG_LIMIT, AgentUIAdapter
from agent_harness.tui.app import HarnessApp
from agent_harness.tui.view import ToolRow
from tests.test_agent_runtime import Scripted, batch, call, reply, setup
from tests.test_context_management import fixture_agent, seed
from tests.test_effective_history import user
from tests.test_session import MODEL, attach

pytestmark = pytest.mark.asyncio


def text(value="done"):
    return reply(TextBlock(text=value))


def app_for(agent, **kw):
    return HarnessApp(AgentUIAdapter(agent, "unit", **kw))


def local(tmp, steps, mode="ask", timeout=10):
    suite = Builtins(tmp, mode=mode, broker=ApprovalBroker(timeout=timeout))
    agent = Agent(
        AgentConfig(model=MODEL),
        Scripted(steps),
        ToolExecutor(suite),
        suite.active(),
        ToolContext(tmp),
    )
    return app_for(agent, suite=suite)


def change(i="a", path="out.txt"):
    return call(i, "write", {"path": path, "content": "new"})


async def until(check):
    async with asyncio.timeout(6):
        while not check():
            await asyncio.sleep(0.02)


async def send(app, p, text="task", wait=True):
    app.editor.load_text(text)
    await p.pause(0.04)
    await p.press("enter")
    if wait:
        await asyncio.wait_for(app.workers.wait_for_complete(), 6)
        await p.pause(0.1)


def visible(app):
    return "\n".join(s.text for s in app.screen._compositor.render_strips())


def rows(app):
    return list(app.query(ToolRow))


async def test_stream_reconciliation_scroll_and_next_run():
    async def stream(*args):
        yield StreamStartEvent(message_id="s")
        for _ in range(900):
            yield TextDeltaEvent(content_index=0, delta="字")
        await release.wait()
        yield StreamDoneEvent(message=text("正式结果").model_copy(update={"id": "s"}))

    release = asyncio.Event()
    agent, client = setup([])
    original = client.stream
    client.stream = stream
    app = app_for(agent)
    async with app.run_test(size=(80, 24)) as p:
        await send(app, p, wait=False)
        await until(lambda: len("".join(app.fragments)) == 900)
        await p.pause(0.2)
        assert "字" in visible(app)
        await p.press("pageup", "x", "enter")
        top = app.feed.scroll_y
        assert top < app.feed.max_scroll_y and app.editor.text == "x"
        assert agent.status.message_count == 1 and app.busy
        await p.pause(0.15)
        assert top == app.feed.scroll_y
        release.set()
        await until(lambda: not app.busy)
        await p.pause(0.15)
        assert (
            len(app.query(Markdown)) == 1
            and "正式结果" in visible(app)
            and "字" not in visible(app)
        )
        client.stream = original
        client.steps.append(text("second"))
        await p.resize_terminal(120, 36)
        await send(app, p, "again")
        assert "正式结果" in client.contexts[-1].model_dump_json()
        assert len(app.query(Markdown)) == 2
        assert not agent._listeners and app.adapter.task is None
    assert app.adapter.closed


async def test_model_failure_then_success_and_cancellation():
    agent, client = setup([ModelRequestError("private"), text("OK")])
    app = app_for(agent)
    async with app.run_test(size=(80, 24)) as p:
        await send(app, p)
        assert "model_error" in visible(app) and "private" not in visible(app)
        await send(app, p)
        assert app.state == "Ready"

        async def stalled(*args):
            yield StreamStartEvent(message_id="partial")
            yield TextDeltaEvent(content_index=0, delta="uncommitted")
            await asyncio.Event().wait()

        client.stream = stalled
        await send(app, p, "third", False)
        await until(lambda: app.stream)
        await p.press("escape")
        await until(lambda: not app.busy)
        assert (
            app.state == "Cancelled"
            and app.stream is None
            and len(app.query(Markdown)) == 1
        )
        assert agent.status.last_stop_reason == "cancelled"


async def test_approval_draft_id_and_duplicate(tmp_path):
    app = local(tmp_path, [batch(change(), change("b", "other.txt")), text()])
    agent = app.adapter.agent
    gate = asyncio.Event()

    async def hold(event, ctx):
        await gate.wait()

    agent.register_hook("before_tool_call", hold)
    async with app.run_test(size=(80, 24)) as p:
        await send(app, p, wait=False)
        await p.press("x", "f2", "y")
        gate.set()
        await until(lambda: app.pending)
        await p.pause(0.12)
        assert "是否允许创建 out.txt" in visible(app)
        assert app.approval.allow.region.y + 1 == app.approval.deny.region.y
        first = app.pending
        assert first.call_id == "a" and not (tmp_path / "out.txt").exists()
        assert app.focused is app.approval.deny and "允许本次操作" in visible(app)
        await p.press("up", "enter")
        await until(lambda: app.pending and app.pending.call_id == "b")
        assert not app.adapter.decide(first, True)
        assert app.focused is app.approval.deny
        await p.press("enter")
        await until(lambda: not app.busy)
        assert (tmp_path / "out.txt").read_text() == "new" and not (
            tmp_path / "other.txt"
        ).exists()
        assert len(rows(app)) == 2 and "权限拒绝" in str(rows(app)[1].title)
        assert app.editor.text == "x\ny" and app.focused is app.editor
        assert not app.adapter.broker.pending and not app.pending


@pytest.mark.parametrize("key", ["escape", "ctrl+q", "timeout"])
async def test_pending_abort(tmp_path, key):
    app = local(
        tmp_path, [batch(change()), text()], timeout=0.5 if key == "timeout" else 10
    )
    async with app.run_test() as p:
        await send(app, p, wait=False)
        await until(lambda: app.pending)
        request = app.pending
        if key == "ctrl+q":
            await app.action_quit()
        elif key == "timeout":
            await until(lambda: not app.busy)
            assert app.adapter.agent.status.last_stop_reason == "completed"
        else:
            await p.press("up", "escape")
            await until(lambda: not app.busy)
            assert app.adapter.agent.requires_recovery and "未执行" in str(
                rows(app)[0].title
            )
            await send(app, p, "/recover")
            assert not app.adapter.agent.requires_recovery
    assert not app.adapter.broker.pending and not app.adapter.decide(request, True)
    assert not (tmp_path / "out.txt").exists() and not app.adapter.agent.is_running


async def test_hook_decisions_and_read_grouping(tmp_path):
    (tmp_path / "f").write_text("ok")
    calls = [call(str(i), "read", {"path": "f"}) for i in range(4)]
    app = local(tmp_path, [batch(*calls), text()], "auto-approve")

    def control(event, ctx):
        if event.tool_call_id == "2":
            return BeforeToolCallResult(ToolCallDecision.BLOCK, "no")
        if event.tool_call_id == "3":
            return BeforeToolCallResult(ToolCallDecision.REQUIRE_APPROVAL, "inspect")

    agent = app.adapter.agent
    agent.register_hook("before_tool_call", control)
    async with app.run_test() as p:
        await send(app, p, wait=False)
        await until(lambda: app.pending)
        assert "inspect" in app.pending.operation and app.pending.call_id == "3"
        await p.press("up", "enter")
        await until(lambda: not app.busy)
        assert len(rows(app)) == 3 and rows(app)[0].count == 2
        assert "Hook 阻止" in str(rows(app)[1].title)
        assert agent.status.message_count == 7
        agent.register_hook(
            "before_run", lambda e, c: BeforeRunResult(RunDecision.BLOCK, "stop")
        )
        await send(app, p)
        assert "hook_blocked" in visible(app) and agent.status.message_count == 7


async def test_skill_and_failure(tmp_path):
    app = local(
        tmp_path,
        [
            batch(
                call("a", "load_skill", {"name": "text-report"}),
                call("b", "read", {"path": "absent"}),
            ),
            text(),
        ],
    )
    registry = SkillRegistry()
    registry.register(Path("examples/skill_demo/skills/text-report"), source="explicit")
    agent = app.adapter.agent
    agent.set_skills(registry.select())
    agent._executor.permission_policy.registry.register(agent._skills.loader)
    async with app.run_test() as p:
        await send(app, p)
        assert "text-report" in str(rows(app)[0].title)
        assert "TEXT_REPORT_ACTIVE" in "\n".join(rows(app)[0].lines)
        assert "失败" in str(rows(app)[1].title)


async def test_custom_output_and_cancel():
    gate = asyncio.Event()

    @tool
    async def custom(context: ToolContext):
        context.on_output("x" * 20000 + "\x1b[2Joutput")
        await gate.wait()
        return "final output"

    agent, _ = setup(
        [batch(call("a", "custom", {})), text(), batch(call("b", "custom", {}))],
        tools=(custom,),
    )
    app = app_for(agent)
    async with app.run_test() as p:
        await send(app, p, wait=False)
        await until(lambda: rows(app) and "output" in rows(app)[0].lines[-1])
        line = rows(app)[0].lines[-1]
        assert len(line) <= LOG_LIMIT and "\x1b" not in line
        gate.set()
        await until(lambda: not app.busy)
        assert "\n".join(rows(app)[0].lines).count("output") == 1
        gate.clear()
        await send(app, p, wait=False)
        await until(lambda: len(rows(app)) == 2)
        await p.press("escape")
        await until(lambda: not app.busy)
        assert "执行状态未知" in str(rows(app)[1].title)
        assert agent.interrupted_batch.uncertain_call_id == "b"


@pytest.mark.parametrize("where", ["before_run", "before_compaction"])
async def test_cancel_hook_and_compaction(where):
    agent, _, _ = fixture_agent(window=2000, margin=1500)
    seed(agent)
    gate = asyncio.Event()

    async def wait(e, c):
        gate.set()
        await asyncio.Event().wait()

    agent.register_hook(where, wait)
    app = app_for(agent)
    async with app.run_test() as p:
        await send(app, p, wait=False)
        await until(gate.is_set)
        await p.press("escape")
        await until(lambda: not app.busy)
        assert not agent.is_running and agent.status.last_stop_reason == "cancelled"


async def test_restore_limited_history(tmp_path, monkeypatch):
    s, _ = attach(tmp_path, [])
    sid = s.manager.id
    for n in range(35):
        s.agent.append_message(user(f"question{n}"))
        s.agent.append_message(text(f"result{n}"))
    s.close()
    s, client = attach(tmp_path, [text("continued")], sid=sid)
    try:
        m = s.manager
        reads = Mock(wraps=m.get_entry)
        monkeypatch.setattr(m, "get_entry", reads)
        app = app_for(s.agent, session=s)
        async with app.run_test() as p:
            await p.pause(0.2)
            assert reads.call_count == HISTORY_LIMIT
            assert len(app.query(Markdown)) == 30
            for _ in range(5):
                app.status()
            assert reads.call_count == HISTORY_LIMIT
            await send(app, p, "continue")
            assert "result34" in client.contexts[0].model_dump_json()
    finally:
        s.close()


async def test_cli_shared_bootstrap(tmp_path, monkeypatch):
    config = Path("config.example.toml").absolute()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("OPENAI_API_KEY", "test-token")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    answers = Scripted([text("one"), text("two"), text("three"), text()])
    monkeypatch.setattr("agent_harness.cli.main.ModelClient", lambda *a, **kw: answers)
    sessions = []

    async def run(app):
        async with app.run_test() as p:
            sessions.append(app.adapter.session)
            await send(app, p)
            assert app.adapter.agent.status.last_stop_reason == "completed"

    monkeypatch.setattr(HarnessApp, "run_async", run)

    async def start(*options):
        args = parse_args(
            ["chat", "--tui", "--model", "official", "--config", str(config), *options]
        )
        assert await launch(args) == 0

    await start()
    sid = sessions[0].manager.id
    await start("--continue")
    await start("--session", sid)
    await start("--no-session")
    assert all(s.manager.id == sid and s.manager.log.closed for s in sessions[:3])
    assert sessions[-1] is None and "one" in answers.contexts[1].model_dump_json()


async def test_late_event_and_observer_error():
    agent, _ = setup([text("ok"), text("again")])
    app = app_for(agent)
    agent.subscribe(lambda event: 1 / 0)
    original = agent.subscribe

    def subscribe(fn):
        def observe(event):
            fn(event)
            fn(ModelProgress("old", 1, TextDeltaEvent(content_index=0, delta="WRONG")))

        return original(observe)

    agent.subscribe = subscribe
    async with app.run_test() as p:
        await send(app, p)
        await send(app, p)
        assert "WRONG" not in visible(app) and len(app.query(Markdown)) == 2
        assert len(agent._listeners) == 1


async def test_split_sensitive_draft_and_committed_text():
    agent, _ = setup([])
    app = app_for(agent, credentials={"sensitive-example"})
    async with app.run_test() as p:
        for part in (
            "hello sensi",
            "tive-example\n\nAuthoriz",
            "ation: Bear",
            "er private-value",
        ):
            await app.delta(part)
        await p.pause(0.25)
        assert "sensitive-example" not in visible(
            app
        ) and "private-value" not in visible(app)
        await app.finish_stream(
            app.clean("hello sensitive-example\n\nAuthorization: Bearer private-value")
        )
        await p.pause(0.1)
        assert "sensitive-example" not in visible(
            app
        ) and "private-value" not in visible(app)


async def test_failed_render_does_not_cancel_agent():
    agent, _ = setup([text("saved")])
    app = app_for(agent)
    original = app.handle_event

    async def unreliable(event, when):
        if isinstance(event, MessageCommitted):
            raise RuntimeError("broken view")
        await original(event, when)

    app.handle_event = unreliable
    async with app.run_test() as p:
        await send(app, p)
        assert agent.status.last_stop_reason == "completed"
        assert len(app.query(Markdown)) == 1 and "saved" in visible(app)


async def test_close_live_model_releases_session(tmp_path):
    session, client = attach(tmp_path, [])
    started = asyncio.Event()
    finished = asyncio.Event()

    async def stream(*args):
        try:
            yield StreamStartEvent(message_id="s")
            started.set()
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0.05)
            finished.set()

    client.stream = stream
    app = app_for(session.agent, session=session)
    try:
        async with app.run_test() as p:
            await send(app, p, wait=False)
            await until(started.is_set)
            await p.press("ctrl+q")
        assert finished.is_set() and not session.agent.is_running
        assert not session.agent._listeners
    finally:
        session.close()
    reopened, _ = attach(tmp_path, [], sid=session.manager.id)
    reopened.close()


async def test_extension_tool_and_listener_share_agent():
    calls = []

    @tool
    def increment(value: int) -> int:
        return value + 1

    def register(api):
        api.register_tool(increment)
        api.on_event("run_start", lambda event, ctx: calls.append(event.run_id))

    agent, _ = setup([batch(call("a", "increment", {"value": 41})), text(), text()])
    manager = ExtensionManager()
    manager.load_factory(register)
    manager.bind(agent, enable=["increment"])
    try:
        app = app_for(agent)
        async with app.run_test() as p:
            await send(app, p)
            assert "42" in "\n".join(rows(app)[0].lines)
            await send(app, p, "next")
            assert len(set(calls)) == len(calls) == 2
    finally:
        manager.dispose()
    assert not agent._listeners


async def test_compaction_preserves_scrollback():
    agent, client, summary = fixture_agent([text("after")], window=2000, margin=1500)
    seed(agent)
    app = app_for(agent)
    async with app.run_test() as p:
        await app.show_user("previous visible text")
        await send(app, p)
        assert len(summary) == 1
        assert "previous visible text" in visible(app) and "已压缩上下文" in visible(
            app
        )
        assert app.usage.startswith("约 ") and app.state == "Ready"
