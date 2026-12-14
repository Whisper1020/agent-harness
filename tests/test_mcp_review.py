"""Regression tests from the second review."""

import asyncio

import pytest

pytest.importorskip("mcp")
from mcp.types import CallToolResult, TextContent

from agent_harness.extensions import ExtensionManager
from agent_harness.mcp import MCPError, MCPManager
from agent_harness.mcp.adapter import MAX_TEXT, convert_result
from agent_harness.tools import ActiveToolSet, tool
from examples.mcp_demo.http_server import application, listener
from tests.test_mcp_manager import HERE, STD, WEB, invoke


def test_truncation_cross_block():
    r = convert_result(
        CallToolResult(
            content=[TextContent(type="text", text="x" * n) for n in [MAX_TEXT - 2, 60]]
        )
    )
    assert sum(len(b.text) for b in r.content) <= MAX_TEXT
    assert "truncated" in r.content[-1].text


@pytest.mark.asyncio
async def test_nonsecret_env_and_close_during_call(tmp_path):
    local = STD | dict(required=True, env={"PYTHONUTF8": "1"})
    async with MCPManager(dict(calc=local), base_dir=HERE) as m:
        one = await invoke(m, tmp_path, "mcp__calc__multiply", {"a": 1, "b": 1})
        assert "1" in one.content[0].text
        call_task = asyncio.create_task(
            invoke(m, tmp_path, "mcp__calc__delay", {"seconds": 0.4})
        )
        await asyncio.sleep(0.15)
        await asyncio.gather(m.close(), m.close())
        assert call_task.done() and not (await call_task).is_error
    assert "Disconnected" in m.describe()


@pytest.mark.asyncio
async def test_session_tools_filter_collision(tmp_path):
    @tool(name="mcp__calc__multiply")
    def custom() -> int:
        return 1

    ext = ExtensionManager()
    ext.load_factory(lambda api: api.register_tool(custom))
    try:
        async with MCPManager(
            dict(calc=STD | dict(enabled_tools=[])), base_dir=HERE
        ) as manager:
            assert not manager.get_tools() and "0/5" in manager.describe()
            with pytest.raises(MCPError):
                manager.combine(ActiveToolSet([custom]))
        with pytest.raises(MCPError):
            await MCPManager(
                dict(calc=STD), base_dir=HERE, reserved=ext.tool_names
            ).start()
    finally:
        ext.dispose()


@pytest.mark.asyncio
async def test_registry_rollback_invalid_schema(tmp_path):
    (tmp_path / "server.py").write_text(
        """
from mcp.server import MCPServer
from typing import Annotated
from pydantic import WithJsonSchema
s=MCPServer('bad')
@s.tool()
def works()->int: return 1
@s.tool()
def bad(x: Annotated[int,WithJsonSchema({"$ref":"https://example.invalid/schema"})])->int: return x
s.run()
"""
    )
    async with MCPManager(
        dict(calc=STD | dict(args=["server.py"])), base_dir=tmp_path
    ) as m:
        assert not m.get_tools() and "schema" in m.describe()


@pytest.mark.asyncio
async def test_http_call_redirect_after_effect(tmp_path):
    from starlette.responses import RedirectResponse

    app = application()
    sent = []

    async def wrapped(scope, receive, send):
        if scope["type"] == "http" and (
            dict(scope["headers"]).get(b"mcp-method") == b"tools/call"
            or scope["path"] != "/mcp"
        ):
            sent.append(scope["path"])
            return await RedirectResponse("/redirected", 307)(scope, receive, send)
        await app(scope, receive, send)

    from agent_harness.tools.errors import ToolUncertainError

    async with listener(app=wrapped) as url:
        async with MCPManager(
            dict(remote=WEB | dict(url=url, required=True, tool_timeout_sec=3)),
            base_dir=tmp_path,
        ) as m:
            with pytest.raises(ToolUncertainError):
                await invoke(m, tmp_path, "mcp__remote__multiply")
            assert sent == ["/mcp"] and not m.get_tools()
