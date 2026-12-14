"""Real SDK traffic except where a malformed or stalled server is simulated."""

import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("mcp")
import mcp.types as t

from agent_harness.mcp import MCPError, MCPManager
from agent_harness.mcp import capabilities as cap
from agent_harness.tools.approval import ApprovalBroker
from agent_harness.tools.builtins import Builtins
from examples.mcp_demo.capabilities import LOCAL, web
from examples.mcp_demo.http_server import listener
from tests.test_mcp_manager import HERE, STD

pytestmark = pytest.mark.asyncio
URI = "project://architecture"
KEY = "database://schema/{table}"


async def test_lazy_and_separate(tmp_path):
    policy = Builtins(tmp_path, mode="auto-approve")
    async with (
        listener() as url,
        MCPManager(
            dict(
                a=LOCAL,
                b=web(url),
                c=web(url) | dict(resources_enabled=False, prompts_enabled=False),
            ),
            base_dir=HERE,
            policy=policy,
        ) as m,
    ):
        assert m.status()["a"]["catalogs"]["resources"]["state"] == "unloaded"
        assert m.status()["c"]["catalogs"]["resources"]["state"] == "disabled"
        for action in [m.list_resources, m.list_prompts, m.list_resource_templates]:
            with pytest.raises(MCPError):
                await action("c")
        a, b = [(await m.list_resources(n))[0] for n in ("a", "b")]
        assert a.server != b.server and a.key == b.key == URI
        assert "text/markdown" in await m.read_resource("a", URI)
        (tmpl,) = await m.list_resource_templates("b")
        assert tmpl.key == KEY and tmpl.fields() == {"table": True}
        assert (
            m.expand_template("b", KEY, {"table": "two words"})
            == "database://schema/two%20words"
        )
        uri = m.expand_template("b", KEY, {"table": "users"})
        result = await m.read_resource("b", uri)
        assert "quota_k7" in result and "application/json" in result
        for bad in [
            uri,
            "file:///x",
            "https://example.com",
            "not a URI",
            "project://architecture%",
            "\x01",
            "project://user:token@x",
        ]:
            with pytest.raises(MCPError):
                await m.read_resource("a", bad)
        for bad in ["..", ".", "../x", ""]:
            with pytest.raises(MCPError):
                m.expand_template("b", KEY, {"table": bad})
        with pytest.raises(MCPError):
            cap.expand("custom://x/{list*}", {"list": "x"})
        await m.disconnect("a")
        with pytest.raises(MCPError):
            await m.read_resource("a", URI)


@pytest.mark.parametrize("kind", cap.KINDS)
async def test_paged_and_atomic(kind, tmp_path, monkeypatch):
    async with (
        listener() as url,
        MCPManager(
            {"a": web(url)},
            base_dir=tmp_path,
            policy=Builtins(tmp_path, mode="auto-approve"),
        ) as m,
    ):
        s = m._servers["a"]
        name = "list_" + ("resource_templates" if kind == "templates" else kind)
        method = getattr(m, name)
        response = await getattr(s.client, name)()
        field = name[5:]
        first = getattr(response, field)[0]
        one = response.model_copy(update={field: [first], "next_cursor": "next"})
        last = response.model_copy(update={field: []})
        mock = AsyncMock(side_effect=[one, last, one, one, one, response])
        monkeypatch.setattr(s.client, name, mock)
        old = await method("a")
        assert len(old) == 1 and mock.call_args.kwargs["cursor"] == "next"
        for err in ("Repeated", "Duplicate"):
            with pytest.raises(MCPError, match=err):
                await method("a")
            assert tuple(s.catalogs[kind].values()) == old
            assert m.status()["a"]["catalogs"][kind]["state"] == "stale"


async def test_prompts_and_approval(tmp_path, monkeypatch):
    suite = Builtins(tmp_path, broker=ApprovalBroker())
    async with listener() as url, MCPManager({"s": web(url)}, base_dir=tmp_path) as m:
        with pytest.raises(MCPError, match="denied"):
            await m.list_prompts("s")
        m.policy = suite

        def allow(req, status):
            assert not req.call_id
            if status == "requested":
                suite.broker.resolve(req.id, True)

        row = (await m.list_prompts("s", notify=allow))[0]
        assert row.fields() == {"language": True, "focus": False}
        client = m._servers["s"].client
        mock = AsyncMock(wraps=client.get_prompt)
        monkeypatch.setattr(client, "get_prompt", mock)
        for args in [
            None,
            [],
            {"language": 2},
            {"language": "x", "extra": ""},
            {"language": "x" * 4100},
        ]:
            with pytest.raises(MCPError):
                await m.get_prompt("s", row.key, args, notify=allow)
        args = {"language": "Python"}
        with pytest.raises(MCPError, match="denied"):
            await m.get_prompt("s", row.key, args)
        mock.assert_not_called()
        result = await m.get_prompt("s", row.key, args, notify=allow)
        assert (
            result.index("[user]")
            < result.index("[assistant]")
            < result.rindex("[user]")
        )
        assert "Python" in result and "correctness" in result
        assert "security" in await m.get_prompt(
            "s", row.key, args | dict(focus="security"), notify=allow
        )
        suite.mode = "read-only"
        with pytest.raises(MCPError):
            await m.get_prompt("s", row.key, args, notify=allow)
        assert not suite.broker.pending and mock.await_count == 2


async def test_content_limits():
    s = SimpleNamespace(name="s", secrets={"private_key"})
    blob = t.BlobResourceContents(uri=URI, blob="YWJj" * 30000)
    text = t.TextResourceContents(uri=URI, text="a" * 80000)
    result = cap.resource_text(s, URI, t.ReadResourceResult(contents=[blob, text]))
    assert (
        "YWJj" not in result
        and "binary" in result
        and "truncated" in result
        and len(result) <= cap.MAX_SNAPSHOT
    )
    result = cap.prompt_text(
        s,
        "x",
        {},
        t.GetPromptResult(
            messages=[
                t.PromptMessage(
                    role="user",
                    content=t.ImageContent(
                        type="image", data="YWJj", mime_type="image/png"
                    ),
                )
            ]
        ),
    )
    assert "Unsupported image" in result and "YWJj" not in result
    with pytest.raises(MCPError):
        cap.resource_text(
            s,
            URI,
            t.ReadResourceResult(
                contents=[t.TextResourceContents(uri=URI, text="private_key")]
            ),
        )


async def test_read_timeout_cancel(tmp_path, monkeypatch):
    async with (
        listener() as url,
        MCPManager(
            {"s": web(url) | dict(tool_timeout_sec=0.4)},
            base_dir=tmp_path,
            policy=Builtins(tmp_path, mode="auto-approve"),
        ) as m,
    ):
        await m.list_resources("s")
        s = m._servers["s"]
        started = asyncio.Event()

        async def stall(*args):
            started.set()
            await asyncio.sleep(10)

        mock = AsyncMock(side_effect=stall)
        monkeypatch.setattr(s.client, "read_resource", mock)
        with pytest.raises(MCPError, match="timeout"):
            await m.read_resource("s", URI)
        started.clear()
        task = asyncio.create_task(m.read_resource("s", URI))
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert mock.await_count == 2 and not s._calls


@pytest.mark.skipif(
    not os.getenv("LEGACY_MCP_PYTHON"), reason="isolated v1 interpreter"
)
async def test_legacy_capability(tmp_path):
    (tmp_path / "legacy.py").write_text(
        """from mcp.server.fastmcp import FastMCP
m=FastMCP("legacy")
@m.resource("project://architecture")
def architecture()->str:return "legacy data"
@m.prompt()
def hello(name:str)->str:return "hello "+name
m.run()
""",
        encoding="utf8",
    )
    config = LOCAL | dict(
        command=os.environ["LEGACY_MCP_PYTHON"], args=["legacy.py"], watch_changes=True
    )
    async with MCPManager(
        {"s": config}, base_dir=tmp_path, policy=Builtins(tmp_path, mode="auto-approve")
    ) as m:
        assert m.status()["s"]["protocol"] == "2025-11-25"
        await m.list_resources("s")
        await m.list_prompts("s")
        assert "legacy data" in await m.read_resource("s", URI)
        assert "hello Bob" in await m.get_prompt("s", "hello", {"name": "Bob"})
        await m._servers["s"]._notice(
            t.PromptListChangedNotification(method="notifications/prompts/list_changed")
        )
        assert m.status()["s"]["catalogs"]["prompts"]["state"] == "stale"


async def test_completion(tmp_path):
    async with (
        listener() as url,
        MCPManager(
            {"s": web(url)},
            base_dir=tmp_path,
            policy=Builtins(tmp_path, mode="auto-approve"),
        ) as m,
    ):
        await m.list_prompts("s")
        await m.list_resource_templates("s")
        assert await m.complete("s", "prompts", "code_review", "language", "Py") == (
            "Python",
        )
        assert await m.complete("s", "templates", KEY, "table", "u") == ("users",)
        with pytest.raises(MCPError):
            await m.complete("s", "templates", KEY, "other", "x")


async def test_watch_and_close(tmp_path):
    (tmp_path / "watch.py").write_text(
        """from mcp.server import MCPServer
from mcp.server.subscriptions import InMemorySubscriptionBus,ToolsListChanged
bus=InMemorySubscriptionBus()
m=MCPServer("watch",subscriptions=bus)
@m.tool()
async def change()->str:
    await bus.publish(ToolsListChanged())
    await bus.publish(ToolsListChanged())
    return "done"
m.run()
""",
        encoding="utf8",
    )
    from tests.test_mcp_manager import invoke

    async with MCPManager(
        {"s": STD | dict(args=["watch.py"], watch_changes=True)}, base_dir=tmp_path
    ) as m:
        async with asyncio.timeout(4):
            while m.status()["s"]["watch"] == "starting":
                await asyncio.sleep(0.02)
        assert "tools" in m.status()["s"]["watch"], m.describe()
        await invoke(m, tmp_path, "mcp__s__change", {})
        async with asyncio.timeout(4):
            while m.get_tools() or m._servers["s"].serial < 2:
                await asyncio.sleep(0.02)
        assert m.status()["s"]["catalogs"]["tools"]["state"] == "stale"
        assert m._servers["s"].serial == 2
        await m.refresh("s")
        assert m.get_tools()
    assert not any(t.get_name().startswith("mcp:") for t in asyncio.all_tasks())
