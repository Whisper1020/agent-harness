"""Billable, bounded acceptance against the official example providers only."""

import asyncio
import json
import tempfile
from contextlib import aclosing
from pathlib import Path
from time import perf_counter

from agent_harness.agent import Agent, AgentConfig, AgentToolResultMessage
from agent_harness.agent.progress import PermissionRequested
from agent_harness.config import load_config
from agent_harness.core.messages import AssistantMessage, ToolCallBlock
from agent_harness.extensions import ExtensionManager
from agent_harness.llm.accounting import capture_cached_tokens
from agent_harness.llm.client import ModelClient
from agent_harness.llm.types import RequestOptions
from agent_harness.mcp import MCPManager
from agent_harness.tools import ActiveToolSet, ToolContext, ToolExecutor, tool
from agent_harness.tools.approval import ApprovalBroker
from agent_harness.tools.builtins import Builtins

from .benchmark import catalog, selection
from .run_demo import add, multiply

ROOT = Path(__file__).resolve().parents[2]
SEARCH = "search_tools"
MULT = "mcp__calculator__multiply"
MARK = "mcp__calculator__mark"
QUESTION = "请使用可用的计算工具计算 123 × 456。"


class ObservedClient(ModelClient):
    async def stream(self, model, context, options=None):
        self.trace.append([t.name for t in context.tools])
        async with aclosing(super().stream(model, context, options)) as stream:
            async for event in stream:
                yield event


@tool(exposure="deferred")
def add_bonus(value: int):
    """Apply the project bonus to an integer value."""
    return value + 7


def build(config, root, alias, active, suite=None):
    model = config.select_model(alias)
    provider = config.providers[model.provider]
    if (
        provider.base_url.rstrip("/") != "https://api.openai.com/v1"
        or provider.api_key_env != "OPENAI_API_KEY"
    ):
        raise ValueError("Official example endpoint required.")
    client = ObservedClient(config, env_file=ROOT / ".env")
    options = RequestOptions(timeout=60, max_retries=0, max_tokens=1200)
    agent = Agent(
        AgentConfig(model=model, max_turns=7, request_options=options),
        client,
        ToolExecutor(suite),
        active,
        ToolContext(root),
    )
    return agent, client, model.id


async def check(target, label, prompt, expected, answer, *, deferred=(), denied=False):
    agent, client, model = target
    client.trace = []
    start = perf_counter()
    with capture_cached_tokens() as cached:
        result = await agent.run(prompt)
    duration = round(perf_counter() - start, 3)
    outputs = [x for x in result.new_messages if isinstance(x, AgentToolResultMessage)]
    calls = [x.message.tool_name for x in outputs]
    actual = [n for n in calls if n != SEARCH]
    errors = [
        (x.message.tool_name, (x.details or {}).get("error_code"))
        for x in outputs
        if x.message.is_error
    ]
    queries = [
        block.arguments.get("query", "")[:100]
        for m in result.new_messages
        if isinstance(m, AssistantMessage)
        for block in m.content
        if isinstance(block, ToolCallBlock) and block.name == SEARCH and block.arguments
    ]
    scheduled = {
        t["name"]
        for x in outputs
        if x.message.tool_name == SEARCH and not x.message.is_error
        for t in json.loads(x.message.content[0].text)["scheduled_tools"]
    }
    trace = client.trace
    ok = bool(result.completed and trace and sorted(actual) == sorted(expected))
    if deferred:
        ok = (
            ok
            and SEARCH in trace[0]
            and all(
                n not in trace[0]
                and n in scheduled
                and any(n in req for req in trace[1:])
                and calls.index(SEARCH) < calls.index(n)
                for n in deferred
            )
        )
    else:
        ok = ok and SEARCH not in calls and all(n in trace[0] for n in expected)
    if denied:
        ok = ok and errors == [(MARK, "permission_denied")]
    else:
        ok = (
            ok
            and not errors
            and answer in (result.final_text or "").replace(",", "")
            and any(
                answer in x.message.content[0].text
                for x in outputs
                if x.message.tool_name != SEARCH and x.message.content
            )
        )
    usage = result.usage
    print(
        json.dumps(
            dict(
                label=label,
                model=model,
                verified=ok,
                stop=result.stop_reason,
                calls=calls,
                errors=errors,
                queries=queries,
                requests=result.model_call_count,
                input_tokens=usage.input_tokens if usage else None,
                output_tokens=usage.output_tokens if usage else None,
                cached_input=cached,
                seconds=duration,
                tools=trace,
            ),
            ensure_ascii=False,
        ),
        flush=True,
    )
    return ok


async def checks(root):
    cfg = load_config(ROOT / "config.example.toml")
    active = ActiveToolSet([multiply, add.with_exposure("deferred")])
    yield await check(
        build(cfg, root, "official", active), "A", QUESTION, ["multiply"], "56088"
    )
    local = build(cfg, root, "sol", ActiveToolSet([multiply.with_exposure("deferred")]))
    yield await check(
        local, "B", QUESTION, ["multiply"], "56088", deferred=["multiply"]
    )
    yield await check(
        local,
        "E",
        "请再次使用可用的计算工具将刚才的结果乘以 2。",
        ["multiply"],
        "112176",
        deferred=["multiply"],
    )
    settings = dict(
        enabled=True,
        required=True,
        transport="stdio",
        command="python",
        args=["stdio_server.py"],
        env={"HARNESS_DEMO_DIR": str(root)},
        enabled_tools=["multiply", "mark"],
        exposure="deferred",
    )
    async with MCPManager(
        {"calculator": settings}, base_dir=ROOT / "examples/mcp_demo"
    ) as m:
        tools = {t.definition.name: t for t in m.get_tools()}
        calc = ActiveToolSet([tools[MULT]])
        suite = Builtins(root, mode="auto-approve")
        yield await check(
            build(cfg, root, "official", calc, suite),
            "C",
            "请使用可用的外部计算器工具执行乘法 123 × 456，依据实际工具结果回答。",
            [MULT],
            "56088",
            deferred=[MULT],
        )
        (root / "number.txt").write_text("273", encoding="utf8")
        ext = ExtensionManager()
        ext.load_factory(lambda api: api.register_tool(add_bonus))
        suite.extension_tools = {"add_bonus"}
        mixed = build(
            cfg,
            root,
            "sol",
            ActiveToolSet([suite.registry.get("read"), tools[MULT]]),
            suite,
        )
        try:
            ext.bind(mixed[0], enable=["add_bonus"])
            yield await check(
                mixed,
                "D",
                "用本地 read 读取 number.txt 的整数，使用外部计算器的乘法工具把它乘以 17，再调用项目的 bonus 加成工具处理乘积。每步实际使用工具，仅回答最后的整数。",
                ["read", MULT, "add_bonus"],
                "4648",
                deferred=[MULT, "add_bonus"],
            )
        finally:
            ext.dispose()
        marker = root / "calls.txt"
        for allow in (False, True):
            policy = Builtins(root, mode="ask", broker=ApprovalBroker(timeout=5))
            target = build(cfg, root, "sol", ActiveToolSet([tools[MARK]]), policy)
            approvals = []

            def decide(event):
                if isinstance(event, PermissionRequested):
                    approvals.append(event.request.name)
                    policy.broker.resolve(
                        event.request.id, allow and approvals == [MARK]
                    )

            target[0].subscribe(decide)
            passed = await check(
                target,
                "F-allow" if allow else "F-deny",
                "查找并调用一次外部 mark 工具写入测试标记，seconds 为 0。若被拒绝立即停止，不重试。若成功只回答工具返回的英文单词。",
                [MARK],
                "marked",
                deferred=[MARK],
                denied=not allow,
            )
            count = (
                len(marker.read_text(encoding="utf8").splitlines())
                if marker.exists()
                else 0
            )
            print(
                json.dumps(dict(approved=allow, approvals=approvals, markers=count)),
                flush=True,
            )
            yield passed and approvals == [MARK] and count == int(allow)
    registry = catalog(20)
    for mode in ("direct", "deferred"):
        target = build(cfg, root, "sol", selection(registry, mode))
        yield await check(
            target,
            "G-" + mode,
            QUESTION,
            ["multiply"],
            "56088",
            deferred=[] if mode == "direct" else ["multiply"],
        )


async def main():
    with tempfile.TemporaryDirectory(prefix="harness-demo-") as tmp:
        outcomes = [ok async for ok in checks(Path(tmp))]
    print(sum(outcomes), "/", len(outcomes))
    if not all(outcomes) or len(outcomes) != 9:
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
