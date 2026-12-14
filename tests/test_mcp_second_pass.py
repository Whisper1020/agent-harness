"""Second pass regression tests for cancellation, limits, stale events and transport loss."""

import asyncio
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("mcp")
import mcp.types as t
from mcp.shared.exceptions import MCPError as RemoteError
from mcp_types import CONNECTION_CLOSED

from agent_harness.mcp import MCPError, MCPManager
from agent_harness.mcp.connection import Connection
from agent_harness.tools.approval import ApprovalBroker
from agent_harness.tools.builtins import Builtins
from agent_harness.tools.errors import ToolUncertainError
from examples.mcp_demo.capabilities import web
from examples.mcp_demo.http_server import listener
from tests.test_mcp_management import ARGS, MULT, READ, URI, names
from tests.test_mcp_manager import invoke

pytestmark = pytest.mark.asyncio


async def test_close_with_pending_user_access(tmp_path):
    suite = Builtins(tmp_path, broker=ApprovalBroker(timeout=2))
    async with listener() as url:
        async with MCPManager({"a": web(url)}, base_dir=tmp_path, policy=suite) as m:
            ready = asyncio.Event()
            task = asyncio.create_task(
                m.list_resources("a", notify=lambda *_: ready.set())
            )
            await asyncio.wait_for(ready.wait(), 2)
            await m.close()
            try:
                assert not suite.broker.pending and not m.get_tools()
            finally:
                await asyncio.gather(task, return_exceptions=True)


async def test_stale_and_late(tmp_path, monkeypatch):
    async with listener() as url, MCPManager({"a": web(url)}, base_dir=tmp_path) as m:
        s = m._servers["a"]
        original = s.client.list_tools

        async def racing(**kwargs):
            page = await original(**kwargs)
            s.invalidate("tools")
            return page

        monkeypatch.setattr(s.client, "list_tools", racing)
        with pytest.raises(MCPError, match="changed"):
            await m.refresh("a")
        assert MULT not in names(m)
        await m.reconnect("a")
        assert MULT in names(m)
        s.invalidate("tools")
        assert MULT in names(m)
        active = m._servers["a"]
        with monkeypatch.context() as mp:
            waiting = asyncio.Event()

            async def wait(self):
                waiting.set()
                await asyncio.sleep(20)

            mp.setattr(Connection, "start", wait)
            task = asyncio.create_task(m.reconnect("a"))
            await asyncio.wait_for(waiting.wait(), 3)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not m.get_tools() and active.owner is None
        await m.connect("a")
        assert MULT in names(m)


async def test_shutdown_failure(tmp_path, monkeypatch):
    async with listener() as url, MCPManager({"a": web(url)}, base_dir=tmp_path) as m:
        s = m._servers["a"]
        original = s.close

        async def failed():
            await original()
            raise RuntimeError("sensitive failure")

        with monkeypatch.context() as mp:
            mp.setattr(s, "close", failed)
            with pytest.raises(MCPError, match="shutdown failed"):
                await m.disconnect("a")
            assert not m.get_tools()


async def test_response_limit_and_disconnect(tmp_path, monkeypatch):
    async with (
        listener() as url,
        MCPManager(
            {"a": web(url)},
            base_dir=tmp_path,
            policy=Builtins(tmp_path, mode="auto-approve"),
        ) as m,
    ):
        await m.list_resources("a")
        client = m._servers["a"].client
        response = t.ReadResourceResult(
            contents=[t.TextResourceContents(uri=URI, text="x" * 1048577)]
        )
        mock = AsyncMock(
            side_effect=[
                response,
                RemoteError(code=CONNECTION_CLOSED, message="private"),
            ]
        )
        monkeypatch.setattr(client, "read_resource", mock)
        with pytest.raises(MCPError, match="limit"):
            await m.read_resource("a", URI)
        with pytest.raises(ToolUncertainError):
            await invoke(m, tmp_path, READ, ARGS)
        assert not m.get_tools() and "private" not in m.describe()
        assert mock.await_count == 2
