"""Live local transport, ordinary execution and changes between runs."""

import pytest

pytest.importorskip("mcp")
from agent_harness.mcp import MCPManager
from agent_harness.tools import ToolExecutor
from agent_harness.tools.builtins import Builtins
from examples.mcp_demo.capabilities import server, shift, web
from examples.mcp_demo.http_server import listener
from tests.test_agent_runtime import batch, call, setup
from tests.test_tool_exposure import SEARCH, data, end, names, results, search

pytestmark = pytest.mark.asyncio


async def test_mcp_lifecycle(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    suite = Builtins(tmp_path, mode="auto-approve")
    async with (
        listener() as url,
        MCPManager(
            {"calc": web(url) | dict(exposure="deferred", disabled_tools=["mark"])},
            base_dir=tmp_path,
        ) as m,
    ):
        name = "mcp__calc__multiply"
        a, c = setup(
            [
                batch(search(query="multiply"), search("denied", "mark")),
                batch(call("x", name)),
                end(),
            ],
            tools=m.get_tools(),
            executor=ToolExecutor(suite),
        )
        m.bind(a, suite)
        assert all(
            t.server_name == "calc" and t.original_name
            for t in a.tool_catalog()
            if t.source == "mcp"
        )
        r = await a.run("calculate")
        assert name not in names(c.contexts[0]) and name in names(c.contexts[1])
        assert (
            "read_mcp_resource" in names(c.contexts[0]) and data(r, 1)["matched"] == 0
        )
        assert "6" in results(r)[2].message.content[0].text

        async def query(i, keyword):
            c.steps.extend([batch(search(i, keyword)), end()])
            return data(await a.run("query"))["matched"]

        server.add_tool(shift)
        try:
            await m.refresh("calc")
            assert not await query("new", "shift")
            await m.set_tool("calc", "shift", True)
            assert await query("enabled", "shift") == 1
            await m.set_tool("calc", "multiply", False)
            assert not await query("off", "multiply")
        finally:
            server.remove_tool("shift")
        await m.refresh("calc")
        assert not await query("removed", "shift")
        await m.disconnect("calc")
        c.steps.append(end())
        await a.run("down")
        assert not c.contexts[-1].tools
        await m.reconnect("calc")
        assert not await query("still-off", "multiply")
        await m.set_tool("calc", "multiply", True)
        assert await query("restored", "multiply") == 1


async def test_hidden_server(tmp_path):
    async with (
        listener() as url,
        MCPManager(
            {"private": web(url) | dict(exposure="hidden", resources_enabled=False)},
            base_dir=tmp_path,
        ) as m,
    ):
        assert m.get_tools()
        a, c = setup([end()], tools=m.get_tools())
        await a.run("check")
        assert not c.contexts[0].tools and SEARCH not in str(c.contexts)
