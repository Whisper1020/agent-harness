"""Opt-in, bounded official OpenAI checks. Only local demo servers and synthetic data."""

import asyncio
import tempfile
from pathlib import Path

from agent_harness.agent import Agent, AgentConfig, AgentToolResultMessage
from agent_harness.agent.progress import PermissionRequested
from agent_harness.config import load_config
from agent_harness.llm.client import ModelClient
from agent_harness.llm.types import RequestOptions
from agent_harness.mcp import MCPManager
from agent_harness.tools import ActiveToolSet, ToolContext, ToolExecutor
from agent_harness.tools.approval import ApprovalBroker
from agent_harness.tools.builtins import Builtins
from examples.mcp_demo.http_server import listener

HERE = Path(__file__).resolve().parent
LOCAL = "mcp__calculator__multiply"
WEB = "mcp__web__multiply"
MARK = "mcp__calculator__mark"


async def verify(root, url):
    config = load_config(HERE.parents[1] / "config.example.toml")
    client = ModelClient(config, env_file=HERE.parents[1] / ".env")
    suite = Builtins(root, mode="ask", broker=ApprovalBroker(timeout=10))
    (root / "number.txt").write_text("273", encoding="utf8")
    marker = root / "calls.txt"
    servers = dict(
        calculator=dict(
            transport="stdio",
            command="python",
            args=["stdio_server.py"],
            env={"HARNESS_DEMO_DIR": str(root)},
            enabled_tools=["multiply", "mark"],
            enabled=True,
            required=True,
        ),
        web=dict(
            transport="streamable_http",
            url=url,
            enabled=True,
            required=True,
            enabled_tools=["multiply"],
        ),
    )
    async with MCPManager(servers, base_dir=HERE) as manager:
        print(manager.describe(), flush=True)
        tools = manager.combine(suite.registry.select(["read"]))
        for alias in ("sol", "official"):
            model = config.select_model(alias)
            provider = config.providers[model.provider]
            if (
                provider.base_url.rstrip("/") != "https://api.openai.com/v1"
                or provider.api_key_env != "OPENAI_API_KEY"
            ):
                raise ValueError("Expected the official example provider.")
            agent = Agent(
                AgentConfig(
                    model=model,
                    max_turns=4,
                    request_options=RequestOptions(
                        max_tokens=1200, max_retries=0, timeout=60
                    ),
                ),
                client,
                ToolExecutor(suite),
                tools,
                ToolContext(root),
            )
            decisions = []

            def decide(event):
                if isinstance(event, PermissionRequested):
                    req = event.request
                    allowed = bool(decisions and decisions.pop(0) == req.name)
                    suite.broker.resolve(req.id, allowed)

            agent.subscribe(decide)

            async def check(label, prompt, expected, answer="", deny=False):
                decisions[:] = [] if deny else [n for n in expected if n != "read"]
                agent.set_active_tools(ActiveToolSet([tools.get(n) for n in expected]))
                result = await agent.run(prompt)
                outputs = [
                    m
                    for m in result.new_messages
                    if isinstance(m, AgentToolResultMessage)
                ]
                names = [m.message.tool_name for m in outputs]
                codes = [
                    m.details.get("error_code") if m.details else None for m in outputs
                ]
                matched = (
                    result.completed
                    and names == expected
                    and codes
                    == (["permission_denied"] if deny else [None] * len(names))
                    and answer in (result.final_text or "").replace(",", "")
                    and (not answer or answer in outputs[-1].message.content[0].text)
                )
                print(
                    model.id,
                    provider.api_protocol,
                    label,
                    result.stop_reason,
                    names,
                    codes,
                    "requests",
                    result.model_call_count,
                    "verified",
                    matched,
                    flush=True,
                )
                return matched

            if alias == "official":
                yield await check(
                    "HTTP", "请使用可用工具计算 123 × 456。只回答整数。", [WEB], "56088"
                )
                continue
            first = await check(
                "stdio", "请使用可用工具计算 123 × 456。只回答整数。", [LOCAL], "56088"
            )
            yield first
            if not first:
                continue
            yield await check(
                "history", "用工具将刚才的结果乘以 2。只回答整数。", [LOCAL], "112176"
            )
            yield await check(
                "mixed",
                "先调用 read 读取 number.txt，再用乘法工具将文件中的数乘以 17。只回答整数。",
                ["read", LOCAL],
                "4641",
            )
            refused = await check(
                "deny",
                "调用一次 mark，seconds 为 0。若被拒绝，停止且不要重试。",
                [MARK],
                deny=True,
            )
            yield refused and not marker.exists()
            allowed = await check(
                "allow", "现在请重新申请一次 mark，seconds 为 0。只调用一次。", [MARK]
            )
            yield (
                allowed
                and marker.exists()
                and len(marker.read_text().splitlines()) == 1
            )


async def main():
    with tempfile.TemporaryDirectory(prefix="harness-demo-") as temp:
        async with listener() as url:
            checks = [ok async for ok in verify(Path(temp), url)]
            print("verified", sum(checks), "/ 6", flush=True)
            if len(checks) != 6 or not all(checks):
                raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
