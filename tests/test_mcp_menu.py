import pytest

pytest.importorskip("mcp")
pytest.importorskip("textual")
from agent_harness.mcp import MCPManager
from agent_harness.tools import ToolExecutor
from agent_harness.tools.approval import ApprovalBroker
from agent_harness.tools.builtins import Builtins
from examples.mcp_demo.capabilities import web
from examples.mcp_demo.http_server import listener
from tests.test_agent_runtime import setup
from tests.test_mcp_tui import capture
from tests.test_tui import app_for, send, text, until, visible


@pytest.mark.asyncio
async def test_mcp_views(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    suite = Builtins(tmp_path, mode="auto-approve", broker=ApprovalBroker())
    async with (
        listener() as url,
        MCPManager({"project": web(url)}, base_dir=tmp_path) as m,
    ):
        suite.mcp = m
        agent, model = setup(
            [text()], tools=m.get_tools(), executor=ToolExecutor(suite)
        )
        app = app_for(agent, suite=suite)
        async with app.run_test(size=(112, 36)) as p:

            async def select(query="", shot=None):
                assert app.pane.selecting, visible(app)
                app.pane.search.value = query
                await p.pause(0.12)
                if shot:
                    capture(app, shot)
                await p.press("enter")
                await until(lambda: not app.busy)
                await p.pause(0.12)

            await send(app, p, "/mcp")
            await select("", "01-servers")
            capture(app, "02-detail")
            await select("Tools")
            old = next(iter(app.pane.shown))
            await select("", "03-tools")
            assert not m.status()["project"]["tools"][0]["enabled"]
            app.pane.choose(old)
            assert not app.busy
            await select()
            assert m.status()["project"]["tools"][0]["enabled"]
            await select("返回")
            await select("Refresh")
            capture(app, "04-refresh")
            await select("Disconnect")
            assert not m.get_tools()
            await select("Connect")
            await select("Reconnect")
            await p.press("escape")
            assert app.focused is app.editor
            app.fill("原有任务")
            await p.press("ctrl+g")
            await select()
            await select("浏览资源")
            await select("", "05-resources")
            await p.press("escape")
            assert app.editor.text == "原有任务" and not model.contexts
            await p.press("ctrl+g")
            await select()
            await select("Prompt")
            await select("", "06-prompts")
            await select('{"language":"Python","focus":"security"}', "07-arguments")
            assert "[assistant]" in visible(app) and not model.contexts, visible(app)
            capture(app, "08-preview")
            await select()
            assert (
                app.editor.text.startswith("原有任务") and "security" in app.editor.text
            )
            assert not model.contexts
            await p.press("enter")
            await until(lambda: not app.busy)
            assert len(model.contexts) == 1
            await send(app, p, "/permission ask")
            assert suite.mode == "ask" and "询问" in visible(app)
            await send(app, p, "/resources project", wait=False)
            await until(lambda: app.pending)
            capture(app, "09-approval")
            await p.press("up", "enter")
            await until(lambda: not app.busy)
            await p.press("enter")
            await until(lambda: app.pending)
            await p.press("enter")
            await until(lambda: not app.busy)
            assert not app.pending and not app.editor.text and not suite.broker.pending
