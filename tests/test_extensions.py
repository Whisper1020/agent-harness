import sys
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from agent_harness.agent.errors import AgentBusyError
from agent_harness.extensions import ExtensionError, ExtensionManager, discover
from agent_harness.tools import ActiveToolSet, tool
from examples.extension_demo.demo_extension import setup as demo
from examples.extension_demo.demo_extension import word_count
from tests.test_agent_runtime import batch, call, multiply, reply, setup
from tests.test_cli import controller
from tests.test_context_management import fixture_agent, seed
from tests.test_session import attach


def words(id="one", text="a b"):
    return call(id, "word_count", {"text": text})


@pytest.mark.parametrize("source", ["global", "project"])
def test_discovery_is_inert(tmp_path, source):
    directory = tmp_path / ".agent-harness" / "extensions"
    directory.mkdir(parents=True)
    marker = tmp_path / "marker"
    for name in ("z", "a"):
        (directory / f"{name}.py").write_text(
            f"from pathlib import Path\nwith Path({str(marker)!r}).open('a') as f: f.write('{name}')\ndef setup(api): pass\n",
            encoding="utf8",
        )
    (directory / "other").mkdir()
    (directory / "other" / "skip.py").write_text("raise AssertionError")
    candidates = discover(tmp_path, source=source)
    assert [c.path.name for c in candidates] == ["a.py", "z.py"]
    assert not marker.exists()
    manager = ExtensionManager()
    before = set(sys.modules)
    manager.load_directory(tmp_path, source=source)
    with pytest.raises(ExtensionError, match="Duplicate"):
        manager.load_file(candidates[0].path)
    assert marker.read_text() == "az"
    assert source in manager.describe()
    manager.dispose()
    assert not any(
        k.startswith("_agent_harness_ext_") for k in set(sys.modules) - before
    )


@pytest.mark.parametrize(
    "code,reason",
    [
        ("pass", "Missing"),
        ("raise ValueError('private')", "Import failed"),
        ("def setup(api): raise ValueError('private')", "Setup failed"),
        ("async def setup(api): pass", "synchronous"),
        ("def setup(api): api.on_event('bad', print)", "Unknown event"),
    ],
)
def test_file_failures(tmp_path, code, reason):
    path = tmp_path / "bad.py"
    path.write_text(code)
    manager = ExtensionManager()
    with pytest.raises(ExtensionError, match=reason) as exc:
        manager.load_file(path)
    assert "private" not in str(exc.value)
    assert manager.describe() == "No extensions."


def test_transactions_and_ownership():
    a, _ = setup([])
    manager = ExtensionManager()
    clean = []
    saved = []

    def first(api):
        saved.append(api)
        api.on_dispose(lambda: clean.append(1))
        api.register_command("good", lambda arg, ctx: arg)

    manager.load_factory(first)
    with pytest.raises(ExtensionError, match="Duplicate"):
        manager.load_factory(first)
    with pytest.raises(ExtensionError, match="ended"):
        saved[0].register_tool(word_count)

    def conflict(api):
        api.on_dispose(lambda: clean.append(2))
        api.register_tool(word_count)
        api.register_command("other", lambda arg, ctx: arg)
        api.register_command("good", lambda arg, ctx: arg)

    with pytest.raises(ExtensionError, match="good"):
        manager.load_factory(conflict)
    assert clean == [2]
    manager.load_factory(demo)
    with pytest.raises(ExtensionError, match="tool"):
        manager.load_factory(demo, name="other")
    with pytest.raises(ExtensionError, match="status"):
        manager.load_factory(lambda api: api.register_command("status", print))
    manager.bind(a, enable=["word_count"])
    assert set(manager.commands) == {"good", "ext-status"}
    assert manager.execute("good", "x") == "x"
    with pytest.raises(ExtensionError):
        manager.load_factory(first)
    manager.dispose()
    manager.dispose()
    assert clean == [2, 1] and a._tools.list_names() == ["multiply"]
    assert manager.commands == {}


def test_existing_tool_and_partial_bind(monkeypatch):
    a, _ = setup([])
    a.subscribe(lambda e: None)
    original = dict(a._listeners)
    manager = ExtensionManager()
    manager.load_factory(lambda api: api.register_tool(multiply))
    with pytest.raises(ExtensionError, match="multiply"):
        manager.bind(a)
    manager.dispose()
    manager = ExtensionManager()
    manager.load_factory(demo)
    manager.load_factory(lambda api: api.on_event("turn_start", lambda e, c: None))
    subscribe = a.subscribe

    def fail_second(listener):
        if len(a._listeners) > 1:
            raise RuntimeError("failed")
        return subscribe(listener)

    monkeypatch.setattr(a, "subscribe", fail_second)
    with pytest.raises(RuntimeError):
        manager.bind(a, enable=["word_count"])
    assert a._listeners == original and a._tools.list_names() == ["multiply"]
    assert not manager.commands
    assert manager.combine(a._tools).list_names() == ["multiply"]
    manager.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_model_and_execution(enabled):
    a, client = setup([batch(words(), words("two", 1)), reply()], tools=())
    manager = ExtensionManager()
    manager.load_factory(demo)
    names = ["word_count"] if enabled else []
    manager.bind(a, enable=names)
    assert bool((await a.context_usage()).tools) == enabled
    result = await a.run("count")
    assert result.completed and result.tool_call_count == 2
    assert [t.name for t in client.contexts[0].tools] == names
    one, two = client.contexts[-1].messages[-2:]
    assert [one.tool_call_id, two.tool_call_id] == ["one", "two"]
    assert one.is_error != enabled and two.is_error
    if enabled:
        assert one.content[0].text == "2"
    assert manager.execute("ext-status").count("'result'") == 2
    manager.dispose()


@pytest.mark.asyncio
async def test_observers_compaction_and_busy():
    a, c, _ = fixture_agent([reply(), reply()])
    seed(a)
    events = []
    manager = ExtensionManager()

    def record(event, ctx):
        events.append(type(event).__name__)
        return False

    def fail(event, ctx):
        event.message.content.clear()
        raise ValueError

    def check(event, ctx):
        with pytest.raises(AgentBusyError):
            manager.dispose()
        with pytest.raises(ExtensionError):
            manager.execute("test")
        events.append("busy")

    def register(api):
        for name in (
            "compaction_start",
            "compaction_end",
            "run_start",
            "turn_start",
            "run_end",
        ):
            api.on_event(name, record)
        api.on_event("message_committed", fail)
        api.register_command("test", lambda arg, ctx: "")

    def other(api):
        api.on_event("run_start", check)
        api.on_event("compaction_start", check)

    manager.load_factory(register)
    manager.load_factory(other)
    manager.bind(a)
    await a.compact()
    assert (await a.run("preserved")).completed
    assert events == [
        "CompactionStart",
        "busy",
        "CompactionEnd",
        "RunStart",
        "busy",
        "TurnStart",
        "RunEnd",
    ]
    assert a.state.messages[-2].content[0].text == "preserved"
    manager.dispose()
    events.clear()
    await a.run("again")
    assert events == []


@pytest.mark.asyncio
async def test_command_snapshot_and_cli(monkeypatch):
    a, _ = setup([])
    app, lines = controller(a)
    m = ExtensionManager()
    snapshots = []

    def query(arg, ctx):
        snapshots.append(ctx)
        return f"{arg}@{ctx.model}"

    def register(api):
        api.register_command("inspect", query, "Inspect tools")
        api.register_command("broken", lambda arg, ctx: 1 / 0)

    m.load_factory(register)
    m.bind(a)
    app.extensions = m
    monkeypatch.setattr(a, "active_history", lambda: pytest.fail("history loaded"))
    app.submit("/help")
    app.submit("/extensions")
    assert any("/inspect" in line for line in lines)
    assert "bound" in lines[-1]
    app.submit("/inspect   one  two")
    assert lines[-1] == "one  two@unit"
    ctx = snapshots[0]
    assert ctx.cwd == Path.cwd() and ctx.active_tools == ("multiply",)
    with pytest.raises(FrozenInstanceError):
        ctx.model = "bad"
    app.submit("/model b")
    app.submit("/inspect ok")
    assert lines[-1] == "ok@b"
    app.submit("/broken")
    assert "failed" in lines[-1]
    assert a.status.message_count == 0
    app.submit("new")
    app.submit("/inspect ignored")
    assert "Wait" in lines[-1]
    await app.close()
    m.dispose()


@pytest.mark.asyncio
async def test_session_transitions(tmp_path):
    s, c = attach(tmp_path, [batch(words()), reply(), reply(), reply()])
    manager = ExtensionManager()
    events = []

    def count(api):
        events.append("setup")
        api.on_event("run_start", lambda event, ctx: events.append(ctx.model))

    try:
        manager.load_factory(demo)
        manager.load_factory(count)
        manager.bind(s.agent, enable=["word_count"])
        assert (await s.agent.run("first")).completed
        sid = s.manager.id
        head = s.manager.head
        expected = s.agent.state.messages
        s.command("/tree", "root")
        s.command("/tree", head)
        s.command("/fork", head)
        assert (await s.agent.run("second")).completed
        s.command("/reset", "")
        s.command("/resume", sid)
        assert s.agent.state.messages == expected
        assert expected[-2].message.tool_call_id == "one"
        assert expected[-2].message.content[0].text == "2"
        assert (await s.agent.run("third")).completed
        assert events == ["setup", "unit", "unit", "unit"]
        assert manager.execute("ext-status").count("'result'") == 1
    finally:
        manager.dispose()
        s.close()


@pytest.mark.asyncio
async def test_isolated_agents_and_replacement():
    a, _ = setup([batch(words()), reply()])
    b, _ = setup([])
    m, n = ExtensionManager(), ExtensionManager()
    for manager, agent in ((m, a), (n, b)):
        manager.load_factory(demo)
        manager.bind(agent, enable=["word_count"])
    await a.run("first")
    assert "'result'" in m.execute("ext-status")
    assert "'result'" not in n.execute("ext-status")

    @tool(name="word_count")
    def replacement(text: str):
        return 0

    a.set_active_tools(ActiveToolSet([replacement]))
    m.dispose()
    assert a._tools.get("word_count") is replacement
    assert b._tools.get("word_count") is word_count
    n.dispose()


def test_cleanup_failure_does_not_leak_or_skip_other_callbacks():
    a, _ = setup([])
    m = ExtensionManager()
    calls = []

    def broken():
        raise RuntimeError("private")

    def register(api):
        api.on_dispose(lambda: calls.append("done"))
        api.on_dispose(broken)

    m.load_factory(register)
    m.load_factory(demo)
    m.bind(a, enable=["word_count"])
    with pytest.raises(ExtensionError, match="cleanup") as exc:
        m.dispose()
    assert "private" not in str(exc.value)
    assert (
        calls == ["done"] and not a._listeners and a._tools.list_names() == ["multiply"]
    )
    m.dispose()


def test_hardlink_rejected_before_import(tmp_path):
    file = tmp_path / "bad.py"
    marker = tmp_path / "marker"
    file.write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).touch()", encoding="utf8"
    )
    alias = tmp_path / "alias.py"
    alias.hardlink_to(file)
    with pytest.raises(ExtensionError, match="link"):
        ExtensionManager().load_file(alias)
    assert not marker.exists()


def test_setup_abort_releases_and_allows_retry():
    manager = ExtensionManager()
    released = []

    def abort(api):
        api.on_dispose(lambda: released.append(1))
        demo(api)
        raise ValueError("abort")

    with pytest.raises(ExtensionError, match="Setup failed"):
        manager.load_factory(abort, name="retry")
    assert released == [1]
    manager.load_factory(demo, name="retry")
    manager.dispose()


def test_activation_preflight_failure_unsubscribes(monkeypatch):
    manager = ExtensionManager()
    manager.load_factory(demo)
    a, _ = setup([])

    def refuse(*args):
        raise ValueError("preflight")

    with monkeypatch.context() as patch:
        patch.setattr(a, "_preflight", refuse)
        with pytest.raises(ValueError, match="preflight"):
            manager.bind(a, enable=["word_count"])
    assert not a._listeners and not manager.commands
    assert a._tools.list_names() == ["multiply"]
    manager.bind(a, enable=["word_count"])
    manager.dispose()
