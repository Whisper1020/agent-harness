"""Explicit, billable Phase 13.2 acceptance. Uses only synthetic demo data."""

import asyncio
import tempfile
from contextlib import aclosing
from pathlib import Path

from agent_harness.agent import Agent, AgentConfig, AgentToolResultMessage
from agent_harness.config import load_config
from agent_harness.llm.client import ModelClient
from agent_harness.llm.types import RequestOptions
from agent_harness.mcp import MCPManager
from agent_harness.tools import ToolContext, ToolExecutor
from agent_harness.tools.builtins import Builtins

from .capabilities import HERE, server, shift, web
from .http_server import listener
from .stdio_server import add

LIST = "list_mcp_resources"
TPL = "list_mcp_resource_templates"
READ = "read_mcp_resource"
ADD = "mcp__project__add"
SHIFT = "mcp__project__shift"
MUL = "mcp__project__multiply"


class Observed(ModelClient):
    async def stream(self, model, context, options=None):
        self.seen.append(context)
        async with aclosing(super().stream(model, context, options)) as events:
            async for event in events:
                yield event


async def verify(root, url, alias, *, architecture_only=False):
    cfg = load_config(HERE.parents[1] / "config.example.toml")
    model = cfg.select_model(alias)
    provider = cfg.providers[model.provider]
    if (
        provider.base_url.rstrip("/") != "https://api.openai.com/v1"
        or provider.api_key_env != "OPENAI_API_KEY"
    ):
        raise ValueError("Expected the official example provider.")
    client = Observed(cfg, env_file=HERE.parents[1] / ".env")
    client.seen = []
    suite = Builtins(root, mode="auto-approve")
    (root / "number.txt").write_text("273", encoding="utf8")
    settings = web(url) | dict(
        enabled_tools=["multiply", "add", "shift"], required=False
    )
    async with MCPManager({"project": settings}, base_dir=HERE, policy=suite) as m:
        tools = m.combine(suite.registry.select(["read"]))
        agent = Agent(
            AgentConfig(
                model=model,
                max_turns=7,
                request_options=RequestOptions(
                    max_tokens=1200, max_retries=0, timeout=60
                ),
            ),
            client,
            ToolExecutor(suite),
            tools,
            ToolContext(root),
        )
        m.bind(agent, suite)

        async def check(label, task, expected, answers, preview=""):
            client.seen.clear()
            result = await agent.run(task)
            outputs = [
                x for x in result.new_messages if isinstance(x, AgentToolResultMessage)
            ]
            calls = [x.message.tool_name for x in outputs]
            final = (result.final_text or "").replace(",", "").lower()
            # Discovery may include a parallel template lookup. Require the actual
            # architecture read, source, URI and both answer facts independently.
            route = sorted(calls) == sorted(expected)
            if label == "A":
                required = [name for name in calls if name != TPL]
                route = (
                    required == [LIST, READ]
                    and calls.count(TPL) <= 1
                    and any(
                        x.message.tool_name == READ
                        and "[MCP Resource · external data] project · project://architecture"
                        in x.message.content[0].text
                        for x in outputs
                    )
                )
                print(
                    "A evidence",
                    route,
                    "facts in response",
                    [x.lower() in final for x in answers],
                    flush=True,
                )
            ok = (
                result.completed
                and route
                and not any(x.message.is_error for x in outputs)
            )
            ok = ok and all(x.lower() in final for x in answers)
            if expected:
                ok = ok and all(x in str(outputs) for x in answers)
            if preview:
                messages = client.seen[0].messages
                ok = (
                    ok and len(messages) == 1 and preview in messages[0].content[0].text
                )
            if label == "D":
                names = {tool.name for tool in client.seen[0].tools}
                ok = ok and ADD not in names and SHIFT in names
            print(
                label,
                model.id,
                provider.api_protocol,
                result.stop_reason,
                calls,
                "requests",
                len(client.seen),
                "verified",
                ok,
                flush=True,
            )
            agent.reset()
            client.seen.clear()
            return ok

        if alias == "sol":
            yield await check(
                "A",
                "请自行发现并读取 project 服务上的项目架构文档。协调器和 FIFO 队列的确切名称是什么？仅依据实际资源作答。",
                [LIST, READ],
                ["Quartz", "Finch-83"],
            )
            if architecture_only:
                return
            yield await check(
                "B",
                "从 project 服务发现数据库表结构的 URI 模板，展开并读取 users 表的真实结构。只回答字段列表。",
                [TPL, READ],
                ["uid", "handle", "quota_k7"],
            )
            await m.list_prompts("project")
            preview = await m.get_prompt(
                "project", "code_review", dict(language="Python", focus="correctness")
            )
            assert not client.seen and "[assistant]" in preview and "Python" in preview
            print("C preview", preview, flush=True)
            yield await check(
                "C",
                preview
                + "\nReview this Python function: def first(xs): return xs[0]. Name the exception raised for an empty list in English.",
                [],
                ["IndexError"],
                preview,
            )
            preview = await m.get_prompt(
                "project", "explain_result", dict(value="the product")
            )
            yield await check(
                "F",
                preview
                + "\n先使用 project 服务的资源发现工具和读取工具确认架构里的队列名。再用本地 read 读取 number.txt，用 project 乘法工具把文件中的数乘以17，报告队列名及乘积。",
                [LIST, READ, "read", MUL],
                ["Finch-83", "4641"],
                preview,
            )
        else:
            assert tools.contains(ADD)
            server.remove_tool("add")
            server.add_tool(shift)
            try:
                await m.refresh("project")
                assert not {ADD, SHIFT}.intersection(
                    t.definition.name for t in m.get_tools()
                )
                await m.set_tool("project", "shift", True)
                yield await check(
                    "D",
                    "调用 project 的 shift 工具处理整数 92。只回复结果。",
                    [SHIFT],
                    ["823"],
                )
            finally:
                server.remove_tool("shift")
                server.add_tool(add)
            await m.disconnect("project")
            assert not m.get_tools() and not tools.get(MUL).available()
            await m.reconnect("project")
            assert not client.seen and not tools.get(MUL).available()
            yield await check(
                "E",
                "请调用 project 的乘法工具计算 123 乘以 456。只回答整数。",
                [MUL],
                ["56088"],
            )


async def main():
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--architecture-only", action="store_true")
    only = parser.parse_args().architecture_only
    with tempfile.TemporaryDirectory(prefix="harness-demo-") as tmp:
        async with listener() as url:
            checks = [
                ok
                for alias in (("sol",) if only else ("sol", "official"))
                async for ok in verify(Path(tmp), url, alias, architecture_only=only)
            ]
            print(sum(checks), "/", len(checks))
            if not all(checks):
                raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
