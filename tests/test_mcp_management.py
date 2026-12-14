"""Management safety, model calls and session snapshots."""

import asyncio
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("mcp")
from agent_harness.agent.errors import AgentBusyError
from agent_harness.agent.progress import PermissionRequested
from agent_harness.cli.app import Controller
from agent_harness.cli.renderer import Renderer
from agent_harness.hooks import BeforeToolCallResult, ToolCallDecision
from agent_harness.mcp import MCPError, MCPManager
from agent_harness.tools import ActiveToolSet, ToolExecutor
from agent_harness.tools.approval import ApprovalBroker
from agent_harness.tools.builtins import Builtins
from examples.mcp_demo.capabilities import revised, server, shift, web
from examples.mcp_demo.http_server import listener
from tests.test_agent_runtime import batch, call, setup
from tests.test_mcp_integration import done
from tests.test_mcp_manager import BAD, STD, WEB, invoke
from tests.test_session import attach

pytestmark = pytest.mark.asyncio
URI = "project://architecture"
READ = "read_mcp_resource"
MULT = "mcp__a__multiply"
LIST = "list_mcp_resources"
ARGS = dict(server_name="a", uri=URI)


def names(m):
    return {t.definition.name for t in m.get_tools()}


async def test_update_dynamic(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    policy = Builtins(tmp_path, mode="auto-approve")
    async with (
        listener() as url,
        MCPManager(
            dict(a=web(url) | dict(disabled_tools=["mark"]), b=web(url)),
            base_dir=tmp_path,
        ) as m,
    ):
        agent, model = setup(
            [done()],
            tools=[*policy.registry.list_tools(), *m.get_tools()],
            executor=ToolExecutor(policy),
        )
        m.bind(agent, policy)
        old = ActiveToolSet(m.get_tools())
        rev = m.status()["a"]["revision"]
        with pytest.raises(MCPError):
            await m.set_tool("a", "mark", True)
        await m.set_tool("a", "multiply", False)
        server.add_tool(shift)
        try:
            await m.refresh("a")
            assert MULT not in names(m) and "mcp__a__shift" not in names(m)
            with pytest.raises(MCPError, match="Expired"):
                await m.set_tool("a", "shift", True, revision=rev)
            await m.set_tool("a", "shift", True)
            assert "732" in str(
                await invoke(m, tmp_path, "mcp__a__shift", {"value": 1})
            )
            server.remove_tool("shift")
            server.add_tool(revised, name="shift")
            await m.refresh("a")
            assert "mcp__a__shift" not in names(m)
            await m.set_tool("a", "shift", True)
            assert "HELLO" in str(
                await invoke(m, tmp_path, "mcp__a__shift", {"value": "hello"})
            )
        finally:
            server.remove_tool("shift")
        await m.refresh("a")
        assert not any(t["original"] == "shift" for t in m.status()["a"]["tools"])
        await m.reconnect("a")
        assert MULT not in names(m)
        await m.set_tool("a", "multiply", True)
        assert (await invoke(m, tmp_path, MULT, active=old)).is_error
        assert (await invoke(m, tmp_path, LIST, {"server_name": "a"}, old)).is_error
        await agent.run("check")
        assert {"read", "mcp__b__multiply", MULT, READ} <= {
            t.name for t in model.contexts[0].tools
        }


async def test_refresh_atomic(tmp_path, monkeypatch):
    async with (
        listener() as url,
        MCPManager(
            {"a": web(url)},
            base_dir=tmp_path,
            policy=Builtins(tmp_path, mode="auto-approve"),
        ) as m,
    ):
        s = m._servers["a"]
        await m.list_resources("a")
        await m.list_prompts("a")
        old = s.entries, s.catalogs
        snapshot = ActiveToolSet(m.get_tools())
        with monkeypatch.context() as mp:
            mp.setattr(
                s.client,
                "list_prompts",
                AsyncMock(side_effect=ValueError("sensitive!")),
            )
            with pytest.raises(MCPError, match="request failed"):
                await m.refresh("a")
        assert (s.entries, s.catalogs) == old and "sensitive" not in m.describe()
        assert MULT not in names(m) and s.available()
        assert (await invoke(m, tmp_path, MULT, active=snapshot)).is_error
        with pytest.raises(MCPError):
            await m.read_resource("a", URI)
        await m.refresh("a")
        assert "Finch" in await m.read_resource("a", URI)
        assert (await invoke(m, tmp_path, MULT, active=snapshot)).is_error
        server.add_tool(shift)
        try:
            m._reserved.add("mcp__a__shift")
            with pytest.raises(MCPError, match="Conflicting"):
                await m.refresh("a")
            assert MULT not in names(m)
        finally:
            server.remove_tool("shift")
        await m.refresh("a")
        assert MULT in names(m)


async def test_required_disabled_failed(tmp_path):
    async with listener() as url:
        with pytest.raises(MCPError, match="Conflicting"):
            async with MCPManager({"a": web(url)}, base_dir=tmp_path, reserved=[READ]):
                pytest.fail()
        async with MCPManager(
            dict(
                a=WEB | dict(url=url, required=True), b=BAD, c=STD | dict(enabled=False)
            ),
            base_dir=tmp_path,
        ) as m:
            assert READ not in names(m)
            for op, name in [
                (m.connect, "a"),
                (m.disconnect, "a"),
                (m.connect, "b"),
                (m.connect, "c"),
                (m.connect, "unknown"),
            ]:
                with pytest.raises(MCPError):
                    await op(name)
            with pytest.raises(MCPError):
                await m.set_tool("c", "mark", True)


async def test_agent_mutual_exclusion(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    suite = Builtins(tmp_path, broker=ApprovalBroker())
    async with listener() as url, MCPManager({"a": web(url)}, base_dir=tmp_path) as m:
        agent, _ = setup(
            [batch(call("x", MULT)), done()],
            tools=m.get_tools(),
            executor=ToolExecutor(suite),
        )
        m.bind(agent, suite)
        waiting = asyncio.Event()

        def notify(*args):
            waiting.set()

        listing = asyncio.create_task(m.list_resources("a", notify=notify))
        await asyncio.wait_for(waiting.wait(), 2)
        with pytest.raises(AgentBusyError):
            await agent.run("busy")
        assert agent.cancel()
        with pytest.raises(asyncio.CancelledError):
            await listing
        assert not suite.broker.pending and not agent.is_running
        waiting.clear()
        agent.subscribe(
            lambda e: waiting.set() if isinstance(e, PermissionRequested) else None
        )
        run = asyncio.create_task(agent.run("do"))
        await asyncio.wait_for(waiting.wait(), 3)
        for op in [m.refresh, m.disconnect, m.reconnect]:
            with pytest.raises(AgentBusyError):
                await op("a")
        suite.broker.resolve(next(iter(suite.broker.pending)), False)
        await run
        await m.disconnect("a")
        with pytest.raises(MCPError):
            await m.disconnect("a")
        assert not names(m)


async def test_executor_denials(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    policy = Builtins(tmp_path, broker=ApprovalBroker())
    async with (
        listener() as url,
        MCPManager({"a": web(url)}, base_dir=tmp_path, policy=policy) as m,
    ):
        policy.mode = "auto-approve"
        await m.list_resources("a")
        policy.mode = "ask"
        client = m._servers["a"].client
        mock = AsyncMock(wraps=client.read_resource)
        monkeypatch.setattr(client, "read_resource", mock)
        steps = []
        for i, args in enumerate(
            [{"uri": URI}, ARGS | {"server_name": "disabled"}, ARGS, ARGS, ARGS]
        ):
            steps.extend([batch(call(str(i), READ, args)), done()])
        agent, _ = setup(steps, tools=m.get_tools(), executor=ToolExecutor(policy))

        async def check():
            return (await agent.run("check")).new_messages[2].details["error_code"]

        assert await check() == "invalid_arguments"
        assert await check() == "invalid_arguments"
        remove = agent.register_hook(
            "before_tool_call",
            lambda e, c: BeforeToolCallResult(ToolCallDecision.BLOCK, "no"),
        )
        assert await check() == "hook_blocked"
        remove()
        agent.subscribe(
            lambda e: (
                policy.broker.resolve(e.request.id, False)
                if isinstance(e, PermissionRequested)
                else None
            )
        )
        assert await check() == "permission_denied"
        policy.mode = "read-only"
        assert await check() == "permission_denied"
        mock.assert_not_called()


async def test_session_snapshot(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    policy = Builtins(tmp_path, mode="auto-approve")
    async with (
        listener() as url,
        MCPManager({"a": web(url)}, base_dir=tmp_path, policy=policy) as m,
    ):
        client = m._servers["a"].client
        mocks = []
        for method in ("get_prompt", "read_resource"):
            mock = AsyncMock(wraps=getattr(client, method))
            monkeypatch.setattr(client, method, mock)
            mocks.append(mock)
        session, model = attach(
            tmp_path,
            [
                batch(call("l", LIST, {"server_name": "a"})),
                batch(call("r", READ, ARGS)),
                done(),
            ],
            tools=m.get_tools(),
            executor=ToolExecutor(policy),
        )
        sid = session.manager.id
        try:
            await m.list_prompts("a")
            snapshot = await m.get_prompt("a", "code_review", {"language": "Go"})
            assert not model.contexts
            result = await session.agent.run(snapshot)
            assert result.completed and len(result.new_messages) == 6
            assert "Finch-83" in str(model.contexts[-1].messages[-1])
            assert snapshot in model.contexts[0].messages[0].content[0].text
            assert (await session.agent.context_usage()).tools > 0
        finally:
            session.close()
        restored, model = attach(tmp_path, [], sid=sid)
        try:
            assert "Finch-83" in str(restored.agent.state.messages)
            assert "Review Go" in str(restored.agent.state.messages)
            assert len(restored.agent.state.messages) == 6 and not model.contexts
            assert [mock.await_count for mock in mocks] == [1, 1]
        finally:
            restored.close()


async def test_cli_preview_confirm(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    suite = Builtins(tmp_path, mode="auto-approve")
    async with listener() as url, MCPManager({"a": web(url)}, base_dir=tmp_path) as m:
        suite.mcp = m
        agent, model = setup(
            [done()], tools=m.get_tools(), executor=ToolExecutor(suite)
        )
        lines = []
        cli = Controller(agent, Renderer(lines.append), "unit", {}, None, suite=suite)
        try:
            for cmd in (
                "/mcp refresh a",
                "/prompts a",
                '/prompts a code_review {"language":"Python"}',
            ):
                cli.submit(cmd)
                await cli.task
            assert not model.contexts and "Python" in cli.snapshot
            cli.submit("/mcp discard")
            assert not cli.snapshot
            for cmd in ("/resources a", "/resources a project://architecture"):
                cli.submit(cmd)
                await cli.task
            assert not model.contexts and "Finch-83" in cli.snapshot
            cli.submit("/mcp use summarize")
            await cli.task
            assert "summarize" in str(model.contexts) and "Finch-83" in str(
                model.contexts
            )
        finally:
            await cli.close()
