"""Phase 12.2. Real controllers, session logs, tools and Textual key routing."""

import asyncio
from pathlib import Path

import pytest

pytest.importorskip("textual")
from textual.widgets import Static

from agent_harness.agent.progress import RunEnd
from agent_harness.extensions import ExtensionManager
from agent_harness.session import SessionManager
from agent_harness.session.entries import Name
from agent_harness.skills import SkillRegistry
from agent_harness.tui.pane import PAGE, paths
from tests.test_agent_runtime import batch, call, setup
from tests.test_context_management import fixture_agent, seed
from tests.test_session import MODEL, attach
from tests.test_tui import app_for, change, local, rows, send, text, until, visible

pytestmark = pytest.mark.asyncio


async def enter(app, p, value):
    app.fill(value)
    await p.pause(0.08)
    await p.press("enter")
    await p.pause(0.08)


async def finish(app, p):
    await until(lambda: not app.busy)
    await p.pause(0.12)


async def test_registry_completion_extensions_and_unknown():
    agent, client = setup([])
    manager = ExtensionManager()
    manager.load_factory(
        lambda api: api.register_command(
            "inspect", lambda arg, ctx: f"{arg}@{ctx.model}", "检查"
        )
    )
    manager.bind(agent)
    app = app_for(agent, extensions=manager)
    try:
        async with app.run_test(size=(80, 24)) as p:
            await p.press("/")
            assert app.menu.option_count > 4
            await p.press("c", "o")
            assert app.menu.option_count == 2
            await p.press("down", "tab")
            assert app.editor.text == "/compact " and not app.busy
            app.fill("/ins")
            await p.pause()
            assert "检查" in visible(app)
            await p.press("enter")
            assert app.editor.text == "/inspect "
            await p.press("a", "enter")
            await finish(app, p)
            assert "a@unit" in visible(app)
            await enter(app, p, "/not_known")
            assert "Unknown command" in visible(app)
            app.fill("example\n/exit")
            await p.pause()
            assert not app.menu.display
            await enter(app, p, "/help")
            assert "/inspect" in visible(app) and "/context" in visible(app)
            assert not client.contexts and not app.history
    finally:
        manager.dispose()


async def test_model_selector_real_switch_and_failure():
    agent, client = setup([text(), text()])
    models = {
        "unit": MODEL,
        "alternate": MODEL.model_copy(
            update={"id": "other", "supports_tools": True, "context_window": 5000}
        ),
        "broken": MODEL,
    }

    def select(key):
        if key == "broken":
            raise ValueError("invalid configuration")
        return models[key]

    used = []
    original = client.stream

    def record(model, *args):
        used.append(model.id)
        return original(model, *args)

    client.stream = record
    app = app_for(agent, models=models, select=select)
    async with app.run_test(size=(100, 30)) as p:
        await send(app, p, "first")
        await enter(app, p, "/model")
        assert app.pane.search.has_focus and "5000" in visible(app)
        await p.press("a", "l", "t", "enter")
        await finish(app, p)
        assert app.model == "other" and app.editor.has_focus
        await send(app, p, "/model broken")
        assert app.dispatch.alias == "alternate" and app.model == "other"
        await send(app, p, "second")
        assert (
            used == ["unit", "other"]
            and "first" in client.contexts[-1].model_dump_json()
        )


async def test_session_filter_navigation_fork_and_failure(tmp_path):
    s, c = attach(
        tmp_path, [text("alpha reply"), text("beta reply"), text("gamma reply")]
    )
    app = app_for(s.agent, session=s)
    try:
        async with app.run_test(size=(100, 30)) as p:
            await send(app, p, "alpha")
            first = s.manager.head
            await send(app, p, "beta")
            sid = s.manager.id
            await send(app, p, "/name 报告demo")
            await send(app, p, "/new")
            assert (
                not app.history and sid != s.manager.id and "alpha" not in visible(app)
            )
            await send(app, p, "gamma")
            await enter(app, p, "/resume")
            await until(lambda: len(app.pane.items) == 2)
            await p.press("d", "e", "m")
            assert "报告demo" in visible(app) and app.menu.option_count == 1
            await p.press("enter")
            await finish(app, p)
            assert (
                sid == s.manager.id
                and "alpha reply" in visible(app)
                and "gamma" not in visible(app)
            )
            await send(app, p, "/resume invalid")
            assert sid == s.manager.id and "beta reply" in visible(app)
            await enter(app, p, "/tree")
            app.pane.search.value = first
            await p.pause()
            await p.press("enter")
            await finish(app, p)
            assert s.manager.head == first and "beta" not in visible(app)
            await enter(app, p, "/fork")
            app.pane.search.value = first
            await p.pause()
            await p.press("enter")
            await finish(app, p)
            assert (
                s.manager.id != sid
                and "alpha reply" in visible(app)
                and "beta" not in visible(app)
            )
            assert len(c.contexts) == 3
    finally:
        s.close()


async def test_context_estimates_and_compaction():
    agent, c, summaries = fixture_agent([text("recent result")], window=5000)
    seed(agent)
    app = app_for(agent)
    async with app.run_test(size=(100, 30)) as p:
        await send(app, p, "task")
        u = await agent.context_usage()
        await send(app, p, "/context")
        assert f"输入估算 {u.total}" in visible(app)
        await send(app, p, "/compact keep KEY")
        assert summaries and "keep KEY" in summaries[-1].model_dump_json()
        assert "压缩完成" in visible(app) and "recent result" in visible(app)


async def test_cancel_compaction_and_exclusion():
    agent, c, _ = fixture_agent(window=5000)
    seed(agent)
    started = asyncio.Event()

    async def wait(*args):
        started.set()
        await asyncio.Event().wait()

    c.complete = wait
    app = app_for(agent, models={"unit": MODEL}, select=lambda a: MODEL)
    async with app.run_test() as p:
        await send(app, p, "/compact", False)
        await until(started.is_set)
        assert app.state == "Compacting"
        assert agent.can_cancel and not agent.can_accept_input
        assert "F6" not in visible(app) and "Esc 取消" in visible(app)
        await enter(app, p, "/model unit")
        assert "Wait for" in visible(app)
        await p.press("escape")
        await finish(app, p)
        assert (
            app.state == "Cancelled"
            and not c.contexts
            and agent.last_compaction is None
        )


async def test_skill_picker_and_explicit_run(tmp_path):
    app = local(tmp_path, [text("success")])
    registry = SkillRegistry()
    registry.register(Path("examples/skill_demo/skills/text-report"), source="explicit")
    agent = app.adapter.agent
    agent.set_skills(registry.select())
    agent._executor.permission_policy.registry.register(agent._skills.loader)
    async with app.run_test(size=(100, 30)) as p:
        await enter(app, p, "/skills")
        assert "text-report" in visible(app) and "explicit" in visible(app)
        await p.press("enter")
        assert (
            app.editor.text == "/skill:text-report " and not agent.status.message_count
        )
        await enter(app, p, "/skill:te")
        assert app.editor.text == "/skill:text-report "
        await p.press("x", "enter")
        await finish(app, p)
        assert agent.status.message_count and "success" in visible(app)
        assert not rows(app)
        assert "TEXT_REPORT_ACTIVE" in str(agent.state.messages)


def gate(client):
    start = asyncio.Event()
    release = asyncio.Event()
    original = client.stream

    async def wait(*args):
        start.set()
        await release.wait()
        async for event in original(*args):
            yield event

    client.stream = wait
    return start, release


@pytest.mark.parametrize("cancel", [True, False])
async def test_control_and_pending(cancel):
    agent, client = setup([batch(call()), text("final"), text("later")])
    started, release = gate(client)
    app = app_for(agent)
    async with app.run_test(size=(110, 36)) as p:
        await send(app, p, wait=False)
        await until(started.is_set)
        await enter(app, p, "/reset")
        assert app.busy and "Wait for" in visible(app)
        app.fill("steer-now")
        await p.press("enter")
        assert app.editor.text == "steer-now"
        await p.press("f6")
        app.fill("follow-later")
        await p.press("f7")
        assert len(app.queued) == 2 and agent.status.message_count == 1
        ids = list(app.queued)
        await p.press("/", "escape")
        assert not app.menu.display and app.busy
        if cancel:
            await p.press("escape")
        release.set()
        await finish(app, p)
        assert not app.queued
        for mid in ids:
            assert visible(app).count(mid[:8]) == 1
        if cancel:
            assert "未处理" in visible(app) and not client.contexts
        else:
            assert len(client.contexts) == 3 and "已提交" in visible(app)
            assert "steer-now" in str(client.contexts[1]) and "follow-later" not in str(
                client.contexts[1]
            )
            assert "follow-later" in str(client.contexts[2])


async def test_paths_history_drafts(tmp_path):
    folder = tmp_path / "测试 目录"
    folder.mkdir()
    (folder / "你好 abc.txt").write_text("hidden content")
    for name in [".env", "a.key", "secret.pem", "config.toml", "secrets.json"]:
        (tmp_path / name).touch()
    app = local(tmp_path, [text()])
    workspace = app.adapter.workspace
    assert [i.value for i in paths(workspace, "")] == ["测试 目录/"]
    for query in ("../", "C:\\", "\\\\share\\", "/", "测试 目录/../"):
        assert not paths(workspace, query)
    async with app.run_test(size=(80, 24)) as p:
        app.fill("检查 @测试 目录\\你好")
        await until(lambda: bool(app.pane.shown))
        await p.press("tab")
        assert app.editor.text == '检查 @"测试 目录/你好 abc.txt" '
        await p.press("enter")
        await finish(app, p)
        assert "hidden content" not in visible(app)
        app.fill("draft")
        await p.press("left", "ctrl+r")
        assert app.pane.search.has_focus
        await p.press("escape")
        assert app.editor.has_focus and app.editor.cursor_location == (0, 4)
        await p.press("ctrl+r", "a", "b", "enter")
        assert "abc.txt" in app.editor.text
        await p.press("f4")
        assert app.editor.text == "draft"
        assert not app.remember("API_KEY=example") and not app.remember(
            "/model alternative"
        )


async def test_approval_preempts_search_and_diff(tmp_path):
    tool = change()
    tool.arguments["content"] = "\n".join(f"line {i}" for i in range(80))
    app = local(tmp_path, [batch(tool), text()])
    started, release = gate(app.adapter.agent._client)
    async with app.run_test(size=(80, 24)) as p:
        await send(app, p, wait=False)
        await until(started.is_set)
        app.fill("draft")
        await p.press("left", "ctrl+r")
        assert app.pane.selecting
        release.set()
        await until(lambda: app.pending and app.approval.deny.has_focus)
        await p.pause(0.15)
        assert not app.menu.display and "拟议" in str(
            app.query_one("#proposal", Static).content
        )
        assert "+line 0" in str(app.query_one("#proposal", Static).content)
        request = app.pending
        old = app.feed.scroll_y
        await p.press("pageup")
        assert app.feed.scroll_y < old
        await p.press("enter")
        await finish(app, p)
        assert not app.adapter.decide(request, True)
        assert not (tmp_path / "out.txt").exists()
        assert "实际修改" not in str(rows(app)[0].lines)
        assert (
            app.editor.has_focus
            and app.editor.text == "draft"
            and app.editor.cursor_location == (0, 4)
        )


async def test_paginated_tree(tmp_path, monkeypatch):
    s, c = attach(tmp_path, [])
    try:
        for i in range(PAGE + 28):
            s.agent.append_message(text(str(i)))
        app = app_for(s.agent, session=s)
        async with app.run_test(size=(80, 24)) as p:
            monkeypatch.setattr(
                s.manager, "get_entry", lambda *args: pytest.fail("loaded body")
            )
            for cmd in ("/tree", "/fork"):
                await enter(app, p, cmd)
                current = app.menu.get_option_at_index(app.menu.highlighted)
                assert app.pane.shown[current.id].value == s.manager.head
                assert s.manager.head[:8] in visible(app)
                await p.press("escape")
            await enter(app, p, "/tree")
            await p.press("pageup")
            assert app.menu.option_count == PAGE
            await p.press("pagedown")
            assert 0 < app.menu.option_count < PAGE
            assert any(i.value == s.manager.head for i in app.pane.shown.values())
            assert app.query_one("#status").region.bottom <= 24
    finally:
        s.close()


async def test_menu_mouse_and_permission_changes(tmp_path):
    app = local(tmp_path, [])
    async with app.run_test(size=(80, 24)) as p:
        app.fill("/perm")
        await p.pause()
        await p.click("#menu", offset=(3, 0))
        await p.pause()
        assert app.pane.kind == "/permission" and app.pane.search.has_focus
        await p.press("r", "e", "a", "enter")
        await finish(app, p)
        assert app.adapter.mode == "read-only" and app.mode == "只读"
        assert "write" not in app.adapter.agent._tools.list_names()
        await send(app, p, "/permission ask")
        assert "write" in app.adapter.agent._tools.list_names()


async def test_pending_selection_does_not_run_obsolete_command():
    agent, c = setup([])
    app = app_for(agent)
    async with app.run_test() as p:
        app.fill("/reset")
        await p.pause()
        old = app.menu.get_option_at_index(0).id
        # Simulate a paste arriving before the queued OptionSelected event.
        app.fill("new draft")
        app.submit(old)
        await p.pause()
        assert app.editor.text == "new draft" and not app.busy
        assert "Conversation reset" not in visible(app)


async def test_interrupted_history_search_and_queue_menu():
    agent, c = setup([text()])
    start, release = gate(c)
    app = app_for(agent)
    async with app.run_test() as p:
        await send(app, p, wait=False)
        await until(start.is_set)
        await p.press("/")
        assert "/cancel" in {i.value for i in app.pane.shown.values()}
        release.set()
        await finish(app, p)
        names = {i.value for i in app.pane.shown.values()}
        assert "/compact" in names and "/cancel" not in names


async def test_invalid_branch_and_metadata_only_session_list(tmp_path, monkeypatch):
    s, c = attach(tmp_path, [batch(call()), text()])
    try:
        await s.agent.run("work")
        head = s.manager.head
        partial = next(
            node
            for node in s.manager.iter_index()
            if node.label == "assistant" and not node.safe
        )
        app = app_for(s.agent, session=s)
        async with app.run_test() as p:
            await enter(app, p, "/tree")
            assert next(i for i in app.pane.items if i.value == partial.id).disabled
            await p.press("escape")
            await send(app, p, "/tree " + partial.id)
            assert s.manager.head == head and len(c.contexts) == 2
            await send(app, p, "/name Archive")
            await send(app, p, "/new")
            monkeypatch.setattr(
                type(s.manager), "get_entry", lambda *args: pytest.fail("body loaded")
            )
            await enter(app, p, "/resume")
            await until(lambda: len(app.pane.items) == 2)
            assert any("Archive" in i.label for i in app.pane.items)
    finally:
        s.close()


async def test_name_lookup_crosses_chunk_boundaries_and_skips_large_records():
    from io import BytesIO

    def record(name):
        return Name(name=name).model_dump_json().encode() + b"\n"

    for trailer in (1, 65510, 65535, 180000):
        data = (
            record("old")
            + b"x" * 120000
            + b"\n"
            + record("最近名称")
            + b"y" * trailer
            + b"\n"
        )
        assert SessionManager._latest_name(BytesIO(data)) == "最近名称"


@pytest.mark.parametrize("drift", [False, True])
async def test_repeated_click_cannot_approve_next_request(tmp_path, drift):
    app = local(tmp_path, [batch(change(), change("b", "second.txt")), text()])
    async with app.run_test(size=(80, 24)) as p:
        await send(app, p, wait=False)
        await until(lambda: app.pending)
        await p.pause(0.14)
        assert "创建新文件" in visible(app)
        button = app.approval.allow
        point = (button.region.x + 3, button.region.y)
        if drift:
            app.CLICK_CHAIN_TIME_THRESHOLD = 2
            await p.click(offset=point)
            await until(lambda: app.pending and app.pending.call_id == "b")
            await p.click(offset=(point[0] + 1, point[1]))
        else:
            await p.click(offset=point, times=2)
        await until(
            lambda: not app.busy or (app.pending and app.pending.call_id == "b")
        )
        assert (tmp_path / "out.txt").is_file()
        assert app.pending and app.pending.call_id == "b"
        button.press()
        await p.pause()
        assert app.adapter.pending(app.pending) and app.approval.deny.has_focus
        assert not (tmp_path / "second.txt").exists()
        await p.press("up", "enter")
        await finish(app, p)
        assert (tmp_path / "second.txt").read_text() == "new"


async def test_pinned_request_while_reading_history(tmp_path):
    from agent_harness.hooks import BeforeToolCallResult, ToolCallDecision

    app = local(tmp_path, [batch(change()), text()])
    app.adapter.agent.register_hook(
        "before_tool_call",
        lambda e, c: BeforeToolCallResult(
            ToolCallDecision.REQUIRE_APPROVAL, "review here"
        ),
    )
    started, release = gate(app.adapter.agent._client)
    async with app.run_test(size=(80, 24)) as p:
        await send(app, p, "task " * 700, False)
        await until(started.is_set)
        await p.pause(0.15)
        await p.press("pageup", "pageup", "pageup")
        y = app.feed.scroll_y
        release.set()
        await until(lambda: app.pending)
        await p.pause(0.2)
        assert app.feed.scroll_y == y and y < app.feed.max_scroll_y
        for word in (
            "write",
            "out.txt",
            "Hook 要求审批",
            "review here",
            "允许本次操作",
        ):
            assert word in visible(app)
        await p.press("end")
        await p.pause()
        assert "拟议修改" in visible(app) and "review here" in visible(app)
        await p.press("escape")
        await finish(app, p)
        assert not (tmp_path / "out.txt").exists()


async def test_file_completion_ends_for_plain_paths(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "demo.txt").touch()
    app = local(tmp_path, [text()])
    async with app.run_test() as p:
        app.fill("read @sr")
        await until(lambda: bool(app.pane.shown))
        await p.press("tab")
        await until(lambda: app.editor.text == "read @src/" and bool(app.pane.shown))
        await p.press("enter")
        await p.pause(0.14)
        assert app.editor.text == "read @src/demo.txt " and not app.menu.display
        await p.press("x")
        assert not app.menu.display
        await p.press("space", "@", "s")
        await until(lambda: bool(app.pane.shown))
        await p.press("escape", "enter")
        await finish(app, p)
        assert app.adapter.agent.status.message_count == 2


async def test_selector_focus(tmp_path):
    app = local(tmp_path, [])
    async with app.run_test() as p:
        await enter(app, p, "/permission")
        for key in ("tab", "shift+tab"):
            await p.press(key)
            assert app.pane.search.has_focus
        await p.press("f5")
        assert (
            app.editor.has_focus
            and app.editor.text == "/permission"
            and not app.menu.display
        )


async def test_same_target_preserves_history_and_transcript(tmp_path):
    s, c = attach(tmp_path, [text("before")])
    try:
        app = app_for(s.agent, session=s)
        async with app.run_test() as p:
            await send(app, p, "alpha")
            before = tuple(app.transcript.children)
            size = s.manager.log.file.seek(0, 2)
            for cmd in ("/resume", "/tree"):
                await enter(app, p, cmd)
                await until(lambda: bool(app.pane.items))
                await p.press("enter")
                await finish(app, p)
                assert (
                    app.history == ["alpha"]
                    and tuple(app.transcript.children) == before
                )
                assert s.manager.log.file.seek(0, 2) == size
    finally:
        s.close()


async def test_mixed_queue_counts_and_retained_draft():
    agent, c = setup([text()])
    started, release = gate(c)
    app = app_for(agent)
    async with app.run_test(size=(80, 24)) as p:
        await send(app, p, wait=False)
        await until(started.is_set)
        app.fill("one")
        await p.press("f6")
        app.fill("two")
        await p.press("f7")
        await p.pause(0.1)
        assert "追加 1" in visible(app) and "后续 1" in visible(app)
        app.fill("next")
        await p.press("escape")
        release.set()
        await finish(app, p)
        assert app.editor.text == "next" and "后续 1" not in visible(app)


async def test_controls_follow_runtime_close_window():
    agent, c = setup([text()])
    started, release = gate(c)
    app = app_for(agent)
    end, hold = asyncio.Event(), asyncio.Event()
    orig = app.handle_event

    async def slow(event, when):
        if isinstance(event, RunEnd):
            end.set()
            await hold.wait()
        await orig(event, when)

    app.handle_event = slow
    async with app.run_test() as p:
        try:
            await send(app, p, wait=False)
            await until(started.is_set)
            assert "F6" in visible(app)
            release.set()
            await until(end.is_set)
            await p.pause(0.15)
            assert app.busy and not agent.is_running
            assert "F6" not in visible(app) and "Esc 取消" not in visible(app)
            await p.press("/")
            assert not {i.value for i in app.pane.shown.values()} & {
                "/follow",
                "/cancel",
            }
            app.fill("retain")
            await p.press("f7")
            assert app.editor.text == "retain" and not app.queued
        finally:
            hold.set()
        await finish(app, p)


async def test_switching_is_not_a_control_window(tmp_path, monkeypatch):
    s, c = attach(tmp_path, [text()])
    try:
        app = app_for(s.agent, session=s)
        inside, release = asyncio.Event(), asyncio.Event()
        original = app.reload_history

        async def pause_reload():
            await original()
            inside.set()
            await release.wait()

        monkeypatch.setattr(app, "reload_history", pause_reload)
        async with app.run_test() as p:
            await send(app, p, "first")
            try:
                await send(app, p, "/new", False)
                await until(inside.is_set)
                await p.pause(0.1)
                assert app.busy and not app.adapter.can_cancel
                assert "F6" not in visible(app) and "Esc 取消" not in visible(app)
                await p.press("x", "f6")
                assert app.editor.text == "x" and not app.queued
            finally:
                release.set()
            await finish(app, p)
    finally:
        s.close()
