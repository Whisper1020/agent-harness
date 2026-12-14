"""Cross-phase coverage for scoped publication and ambiguous resource requests."""

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("mcp")
from mcp.shared.exceptions import MCPError as RemoteError
from mcp_types import INVALID_PARAMS
from starlette.responses import PlainTextResponse

from agent_harness.agent.errors import AgentRecoveryError
from agent_harness.llm.errors import ModelCompatibilityError
from agent_harness.mcp import MCPManager
from agent_harness.tools import ActiveToolSet, ToolExecutor
from agent_harness.tools.builtins import Builtins
from examples.mcp_demo.capabilities import web
from examples.mcp_demo.http_server import application, listener
from tests.test_agent_runtime import batch, call, setup
from tests.test_mcp_management import ARGS, LIST, MULT, READ
from tests.test_tool_exposure import configure, end, names, results, search

pytestmark = pytest.mark.asyncio
ADD = "mcp__a__add"


def bound(m, tools, steps):
    suite = Builtins(Path.cwd(), mode="auto-approve")
    a, c = setup(steps, tools=tools, executor=ToolExecutor(suite))
    m.bind(a, suite)
    return a, c


async def test_subset_survives_management(tmp_path):
    async with listener() as url, MCPManager({"a": web(url)}, base_dir=tmp_path) as m:
        tools = [t for t in m.get_tools() if t.definition.name == MULT]
        a, c = bound(m, tools, [end() for _ in range(4)])
        await a.run("initial")
        await m.refresh("a")
        await a.run("refreshed")
        await m.set_tool("a", "add", False)
        await a.run("toggled")
        await m.reconnect("a")
        await a.run("connected")
        assert [names(ctx) for ctx in c.contexts] == [[MULT]] * 4
        assert tools[0].available() is False


async def test_overrides_survive_refresh_toggle_reconnect(tmp_path):
    async with listener() as url, MCPManager({"a": web(url)}, base_dir=tmp_path) as m:
        modes = {ADD: "hidden", MULT: "deferred", READ: "hidden"}
        tools = [
            t.with_exposure(modes.get(t.definition.name, "direct"))
            for t in m.get_tools()
        ]
        a, c = bound(m, tools, [batch(search()), batch(call("m", MULT)), end()])
        await m.refresh("a")
        await m.set_tool("a", "multiply", False)
        await m.set_tool("a", "multiply", True)
        await m.reconnect("a")
        assert {
            i.name: i.exposure for i in a.tool_catalog() if i.name in modes
        } == modes
        r = await a.run("go")
        assert MULT not in names(c.contexts[0]) and MULT in names(c.contexts[1])
        assert all({ADD, READ}.isdisjoint(names(ctx)) for ctx in c.contexts)
        assert not results(r)[1].message.is_error


async def test_stale_at_first_publication(tmp_path):
    async with listener() as url, MCPManager({"a": web(url)}, base_dir=tmp_path) as m:
        tools = [t for t in m.get_tools() if t.definition.name == MULT]
        a, c = bound(m, tools, [end()])
        m._servers["a"].invalidate("tools")
        await m.refresh("a")
        await a.run("go")
        assert names(c.contexts[0]) == [MULT]


async def test_later_sdk_selection(tmp_path):
    async with listener() as url, MCPManager({"a": web(url)}, base_dir=tmp_path) as m:
        a, c = bound(m, m.get_tools(), [end()])
        await m.refresh("a")
        a.set_active_tools(ActiveToolSet([]))
        await m.refresh("a")
        await a.run("empty")
        assert not names(c.contexts[0])


async def test_named_reconnect_and_recovery(tmp_path):
    async with (
        listener() as url,
        MCPManager({"a": web(url) | dict(exposure="deferred")}, base_dir=tmp_path) as m,
    ):
        a, c = bound(m, m.get_tools(), [batch(call("new", MULT)), end()])
        configure(a, {"type": "function", "name": MULT})
        await m.reconnect("a")
        assert m.status()["a"]["state"] == "Ready"
        await m.disconnect("a")
        with pytest.raises(ModelCompatibilityError):
            await a.run("unavailable")
        assert not c.contexts
        await m.connect("a")
        r = await a.run("connected")
        assert not results(r)[0].message.is_error and MULT in names(c.contexts[0])


@pytest.mark.parametrize(
    "method,name,args",
    [
        (b"resources/read", READ, ARGS),
        (b"resources/list", LIST, {"server_name": "a"}),
        (
            b"resources/templates/list",
            "list_mcp_resource_templates",
            {"server_name": "a"},
        ),
    ],
)
async def test_gateway_after_success(tmp_path, method, name, args):
    app = application()
    statuses = []

    async def gateway(scope, receive, send):
        if (
            scope["type"] == "http"
            and dict(scope["headers"]).get(b"mcp-method") == method
        ):

            async def capture(frame):
                if "status" in frame:
                    statuses.append(frame["status"])

            await app(scope, receive, capture)
            return await PlainTextResponse("private gateway detail", 502)(
                scope, receive, send
            )
        await app(scope, receive, send)

    async with (
        listener(app=gateway) as url,
        MCPManager({"a": web(url)}, base_dir=tmp_path) as m,
    ):
        a, c = bound(
            m,
            m.get_tools(),
            [batch(call("rd1", name, args), call("rd2", name, args)), end()],
        )
        if name == READ:
            await m.list_resources("a")
        r = await a.run("query")
        assert statuses == [200]
        assert r.stop_reason == "execution_unknown" and a.requires_recovery
        assert len(c.contexts) == 1 and not results(r)
        assert "private gateway detail" not in str(r)
        with pytest.raises(AgentRecoveryError):
            a.recover_interrupted_run()
        a.recover_interrupted_run(acknowledge_uncertain_execution=True)
        assert [x.details["error_code"] for x in a.active_history()[-2:]] == [
            "execution_unknown",
            "not_executed",
        ]
        assert not a.requires_recovery and statuses == [200]


async def test_local_failure_and_explicit_rejection(tmp_path, monkeypatch):
    async with listener() as url, MCPManager({"a": web(url)}, base_dir=tmp_path) as m:
        a, _ = bound(
            m,
            m.get_tools(),
            [
                batch(call("rd", READ, ARGS)),
                end(),
                batch(call("rd2", READ, ARGS)),
                end(),
            ],
        )
        remote = AsyncMock(side_effect=RemoteError(INVALID_PARAMS, "private detail"))
        monkeypatch.setattr(m._servers["a"].client, "read_resource", remote)
        r = await a.run("unlisted")
        assert r.completed and results(r)[0].message.is_error and not remote.called
        await m.list_resources("a")
        r = await a.run("rejected")
        assert (
            r.completed and results(r)[0].message.is_error and remote.await_count == 1
        )
        assert "private detail" not in str(r)
