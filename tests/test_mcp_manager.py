import asyncio
import os
import sys
from pathlib import Path

import pytest

pytest.importorskip("mcp")
from starlette.responses import RedirectResponse

from agent_harness.mcp import MCPError, MCPManager
from agent_harness.tools import ActiveToolSet, ToolContext, ToolExecutor
from agent_harness.tools.builtins import Builtins
from agent_harness.tools.errors import ToolTimeoutError, ToolUncertainError
from examples.mcp_demo.http_server import listener
from tests.test_agent_runtime import call

pytestmark = pytest.mark.asyncio
HERE = Path(__file__).resolve().parents[1] / "examples/mcp_demo"
STD = dict(transport="stdio", command="python", args=["stdio_server.py"], enabled=True)
BAD = STD | dict(command="missing-command-for-mcp-test")
WEB = dict(transport="streamable_http", enabled=True)


def invoke(m, tmp, name, args=None, active=None):
    return ToolExecutor(Builtins(tmp, mode="auto-approve")).execute(
        call(name=name, args=args),
        active or ActiveToolSet(m.get_tools()),
        ToolContext(tmp),
    )


def stopped(pid):
    if sys.platform == "win32":
        import ctypes

        kernel = ctypes.windll.kernel32
        handle = kernel.OpenProcess(0x100000, False, pid)
        if not handle:
            return True
        try:
            return kernel.WaitForSingleObject(handle, 0) == 0
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


async def test_http_and_stdio_auth_and_timeouts(tmp_path, monkeypatch, caplog):
    token = "only-for-loopback-demo"
    monkeypatch.setenv("LOCAL_BEARER", token)
    monkeypatch.delenv("TOKEN_MISSING", raising=False)
    async with listener(token) as url:
        web = WEB | dict(url=url)
        configs = dict(
            local=STD | dict(enabled_tools=["add", "multiply"], disabled_tools=["add"]),
            remote=web
            | dict(bearer_token_env_var="LOCAL_BEARER", tool_timeout_sec=0.25),
            missing=web | dict(bearer_token_env_var="TOKEN_MISSING"),
            bad=web,
            absent=BAD,
        )
        m = MCPManager(configs, base_dir=HERE)
        assert m.status()["local"]["state"] == "Configured"
        async with m:
            assert (
                m.status()["remote"]["protocol"]
                == m.status()["local"]["protocol"]
                == "2026-07-28"
            )
            assert m.status()["local"]["identity"] == ("calculator", "1.0")
            assert "1/5" in m.describe(
                "local"
            ) and "authentication failed" in m.describe("bad")
            assert all(
                m.status()[s]["state"] == "Failed" for s in ("bad", "absent", "missing")
            )
            assert token not in m.describe() + caplog.text
            denied = await invoke(m, tmp_path, "mcp__local__add")
            assert denied.details["error_code"] == "tool_not_available"
            failure = await invoke(m, tmp_path, "mcp__remote__failure", {})
            assert failure.is_error and "Demo failure" in failure.content[0].text
            with pytest.raises(ToolTimeoutError):
                await invoke(m, tmp_path, "mcp__remote__delay", {"seconds": 0.5})
            for name, expected in [
                ("local__multiply", 6),
                ("remote__add", 5),
                ("remote__multiply", 6),
            ]:
                result = await invoke(m, tmp_path, "mcp__" + name)
                assert str(expected) in result.content[0].text
            await asyncio.sleep(0.4)
        await m.close()
        assert not m.get_tools() and m.status()["remote"]["state"] == "Disconnected"
        assert not any(t.get_name().startswith("mcp:") for t in asyncio.all_tasks())


async def test_redirect_never_followed(tmp_path, monkeypatch):
    requests = []
    monkeypatch.setenv("LOCAL_BEARER", "temporary-loopback")

    async def redirect(scope, receive, send):
        if scope["type"] != "http":
            raise NotImplementedError
        requests.append(scope["path"])
        await RedirectResponse("/other", 307)(scope, receive, send)

    async with listener(app=redirect) as url:
        async with MCPManager(
            {"test": WEB | dict(url=url, bearer_token_env_var="LOCAL_BEARER")},
            base_dir=tmp_path,
        ) as m:
            assert "redirect rejected" in m.describe()
    assert requests and set(requests) == {"/mcp"}


async def test_required_and_collisions_cleanup(tmp_path):
    script = tmp_path / "server.py"
    script.write_text(
        "import os,pathlib,runpy\npathlib.Path('pid').write_text(str(os.getpid()))\nrunpy.run_path("
        + repr(str(HERE / "stdio_server.py"))
        + ",run_name='__main__')",
        encoding="utf8",
    )
    for conflict in (False, True):
        configs = dict(
            local=STD | dict(args=["server.py"], required=True),
            missing=BAD | dict(required=True),
        )
        reserved = {"mcp__local__multiply"} if conflict else set()
        manager = MCPManager(configs, base_dir=tmp_path, reserved=reserved)
        with pytest.raises(MCPError, match="Conflicting" if conflict else "missing"):
            await manager.start()
        assert not manager.get_tools() and stopped(int((tmp_path / "pid").read_text()))
        await manager.close()


@pytest.mark.parametrize("cancel", [True, False])
async def test_start_abort(tmp_path, cancel):
    code = "import os,time,pathlib;pathlib.Path('pid').write_text(str(os.getpid()));time.sleep(20)"
    configs = dict(
        slow=STD | dict(args=["-c", code], startup_timeout_sec=10 if cancel else 0.6)
    )
    m = MCPManager(configs, base_dir=tmp_path)
    task = asyncio.create_task(m.start())
    if cancel:
        async with asyncio.timeout(5):
            while not (tmp_path / "pid").exists():
                await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        await task
        assert "timeout" in m.describe()
    await m.close()
    assert stopped(int((tmp_path / "pid").read_text()))


async def test_environment_and_exit(tmp_path, monkeypatch, capfd):
    monkeypatch.setenv("HARNESS_ALLOWED", "permitted-value")
    monkeypatch.setenv("OPENAI_API_KEY", "hidden-test-api-key")
    (tmp_path / "server.py").write_text("""
from mcp.server import MCPServer
import os,sys
server=MCPServer("stdio")
print("private-diagnostic",file=sys.stderr)
@server.tool()
def check()->bool:
    return os.getenv("HARNESS_ALLOWED")=="permitted-value" and not os.getenv("OPENAI_API_KEY")
@server.tool()
def stop()->int:
    open("sent","a").write("x")
    os._exit(7)
server.run()
""")
    cfg = STD | dict(
        args=["server.py"], inherit_env=["HARNESS_ALLOWED"], tool_timeout_sec=3
    )
    async with MCPManager(dict(test=cfg), base_dir=tmp_path) as m:
        active = ActiveToolSet(m.get_tools())
        assert (
            "true"
            in (await invoke(m, tmp_path, "mcp__test__check", {})).content[0].text
        )
        with pytest.raises(ToolUncertainError):
            await invoke(m, tmp_path, "mcp__test__stop", {})
        assert not active.available_definitions() and not m.get_tools()
        failed = await invoke(m, tmp_path, "mcp__test__stop", {}, active)
        assert failed.details["error_code"] == "not_executed"
        assert (tmp_path / "sent").read_text() == "x"
    assert "private-diagnostic" not in capfd.readouterr().err


@pytest.mark.skipif(
    not os.getenv("LEGACY_MCP_PYTHON"), reason="set an isolated v1 MCP interpreter"
)
async def test_legacy(tmp_path):
    (tmp_path / "legacy.py").write_text("""
from mcp.server.fastmcp import FastMCP
m=FastMCP("legacy")
@m.tool()
def multiply(a:int,b:int)->int: return a*b
m.run()
""")
    cfg = STD | dict(
        command=os.environ["LEGACY_MCP_PYTHON"], args=["legacy.py"], required=True
    )
    async with MCPManager({"legacy": cfg}, base_dir=tmp_path) as m:
        assert m.status()["legacy"]["protocol"] == "2025-11-25"
        assert (
            "56088"
            in (
                await invoke(m, tmp_path, "mcp__legacy__multiply", {"a": 123, "b": 456})
            )
            .content[0]
            .text
        )
