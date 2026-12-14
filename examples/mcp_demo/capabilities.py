"""Run with python -m examples.mcp_demo.capabilities. No model or API key."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_harness.mcp import MCPManager
from agent_harness.tools.builtins import Builtins

from .http_server import listener
from .stdio_server import server

HERE = Path(__file__).resolve().parent
FLAGS = dict(enabled=True, resources_enabled=True, prompts_enabled=True)
LOCAL = dict(transport="stdio", command="python", args=["stdio_server.py"], **FLAGS)


def web(url):
    return dict(transport="streamable_http", url=url, **FLAGS)


def shift(value: int) -> int:
    """Return input plus 731."""
    return value + 731


def revised(value: str) -> str:
    """Return uppercase text."""
    return value.upper()


async def main():
    with TemporaryDirectory() as tmp:
        policy = Builtins(Path(tmp), mode="auto-approve")
        async with (
            listener() as url,
            MCPManager(
                dict(local=LOCAL, web=web(url)), base_dir=HERE, policy=policy
            ) as m,
        ):
            for name in ("local", "web"):
                print([r.key for r in await m.list_resources(name)])
                print(await m.read_resource(name, "project://architecture"))
                (row,) = await m.list_resource_templates(name)
                print(
                    await m.read_resource(
                        name, m.expand_template(name, row.key, {"table": "users"})
                    )
                )
                print([p.name for p in await m.list_prompts(name)])
                print(await m.get_prompt(name, "code_review", {"language": "Python"}))
            server.add_tool(shift)
            try:
                await m.refresh("web")
                print(m.describe("web"))
                await m.set_tool("web", "shift", True)
                server.remove_tool("shift")
                server.add_tool(revised, name="shift")
                await m.refresh("web")
                assert "mcp__web__shift" not in [
                    t.definition.name for t in m.get_tools()
                ]
            finally:
                server.remove_tool("shift")
            await m.refresh("web")
            await m.set_tool("local", "multiply", False)
            await m.disconnect("local")
            await m.connect("local")
            await m.reconnect("web")
            await m.set_tool("local", "multiply", True)
            print(m.describe())


if __name__ == "__main__":
    asyncio.run(main())
