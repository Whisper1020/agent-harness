"""Exercise SDK v2 low-level servers without hand-crafting protocol messages."""

import pytest

pytest.importorskip("mcp")

from agent_harness.mcp import MCPManager
from agent_harness.tools.errors import ToolUncertainError
from tests.test_mcp_manager import STD, invoke

SERVER = """
import asyncio,sys
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool,ListToolsResult,CallToolResult,TextContent
from mcp.shared.exceptions import MCPError
from mcp_types import HEADER_MISMATCH

async def listing(ctx,params):
    page=bool(params and params.cursor)
    return ListToolsResult(tools=[Tool(name="second" if page else "first",input_schema={"type":"object"},output_schema={"type":"integer"})],
        next_cursor=None if page else "next")

async def execute(ctx,params):
    with open("attempts","a") as stream:
        stream.write(params.name)
    if params.name=="first":
        raise MCPError(HEADER_MISMATCH,"do not repeat")
    return CallToolResult(content=[TextContent(type="text",text="bad")],structured_content="wrong type")

async def run():
    server=Server("empty") if sys.argv[1]=="empty" else Server("paged",on_list_tools=listing,on_call_tool=execute)
    async with stdio_server() as (read,write):
        await server.run(read,write,server.create_initialization_options())

asyncio.run(run())
"""


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["empty", "first", "second"])
async def test_capabilities_pages_and_single_dispatch(tmp_path, case):
    (tmp_path / "server.py").write_text(SERVER)
    cfg = STD | dict(args=["server.py", case], required=True)
    async with MCPManager({"remote": cfg}, base_dir=tmp_path) as manager:
        status = manager.status()["remote"]
        assert status["state"] == "Ready"
        if case == "empty":
            assert "tools" not in status["capabilities"] and not manager.get_tools()
            return
        assert [t["original"] for t in status["tools"]] == ["first", "second"]
        with pytest.raises(ToolUncertainError):
            await invoke(manager, tmp_path, "mcp__remote__" + case, {})
        assert (tmp_path / "attempts").read_text() == case
        assert not manager.get_tools()
