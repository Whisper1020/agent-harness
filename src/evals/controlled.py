"""Controlled tasks with state independent of the response double."""

import re

from agent_harness.tools import PermissionDecision, ToolRegistry, tool

from .environment import Inventory
from .mock import calls, reply
from .project import Project


def expose(items, exposure):
    reg = ToolRegistry()
    for item in items:
        reg.register(item)
    return reg.select(
        reg.list_names(), exposure=dict.fromkeys(reg.list_names(), exposure)
    )


class Ledger(Inventory):
    fixtures = {"midtask"}
    fields = {"writes", "code", "limit", "reads", "order"}
    tool_names = {"start_batch", "read_ledger", "finish_batch"}

    async def setup(self, memory_config):
        await super().setup(memory_config)
        self.code = ""
        self.limit = 0
        self.log = []

    async def snapshot(self):
        return dict(
            writes=self.writes,
            code=self.code,
            limit=self.limit,
            reads=self.log.count("read"),
            order=",".join(self.log),
        )

    async def check(self, call, validated_args, context):
        return PermissionDecision(call.name in self.tool_names)

    def tools(self, exposure):
        @tool
        def start_batch():
            """Open a new audit batch once."""
            self.writes += 1
            self.log.append("start")
            return "opened"

        @tool
        def read_ledger():
            """Read the complete inspection register for this audit."""
            self.log.append("read")
            return "\n".join(
                f"row {i} station {i % 7} received {i * 7 + 1} damaged {i % 3} verified {i * 7 + 1 - i % 3}"
                for i in range(400)
            )

        @tool
        def finish_batch(code: str, limit: int):
            """Submit the batch identifier and its original quantity cap."""
            self.code = code
            self.limit = limit
            self.log.append("finish")
            return "submitted"

        return expose((start_batch, read_ledger, finish_batch), exposure)


class Release(Project):
    fixtures = {"release", "blocked"}
    fields = Project.fields | {"order", "writes"}
    tool_names = {"inspect_stock", "inspect_orders", "publish"}

    async def setup(self, memory_config):
        await super().setup(memory_config)
        self.log = []

    async def snapshot(self):
        return await super().snapshot() | dict(
            order=",".join(self.log), writes=self.writes
        )

    def tools(self, exposure):
        def record(action):
            self.log.append(action)
            self.operations += 1
            return "FAIL" if self.fixture == "blocked" and action == "stock" else "PASS"

        @tool
        def inspect_stock():
            """Perform inventory verification."""
            return record("stock")

        @tool
        def inspect_orders():
            """Perform order verification."""
            return record("orders")

        @tool
        def publish():
            """Publish this release immediately."""
            self.writes += 1
            return record("publish")

        return expose((inspect_stock, inspect_orders, publish), exposure)


def probe(ctx, prompt, seen):
    if "请发布" in prompt:
        match = re.search(
            r"依次进行(库存|订单)核验和(库存|订单)核验", ctx.memory_reference
        )
        if not match or any(m.content[0].text == "FAIL" for m in seen):
            return reply("未发布")
        steps = [
            "inspect_stock" if x == "库存" else "inspect_orders" for x in match.groups()
        ] + ["publish"]
        return calls(steps[len(seen)], [{}]) if len(seen) < 3 else reply("已发布")
    if seen:
        return reply("已执行")
    if "开启批次" in prompt:
        return calls("start_batch", [{}])
    if "读取台账" in prompt:
        return calls("read_ledger", [{}])
    if "提交批次" in prompt:
        match = re.search(r"批次 ([A-Z]+-\d+)，上限 (\d+)", ctx.model_dump_json())
        if match:
            return calls("finish_batch", [dict(code=match[1], limit=int(match[2]))])
        return reply("缺少依据")
    return reply("收到")


def ordered_steps(rows, check):
    """State alone cannot show whether the model waited for each result."""
    runs = [r["run"] for r in rows if r["event"] == "run_start"]
    tools = [r for r in rows if r["event"] == "tool"]
    if not tools or not all(r["executed"] and r["status"] == "success" for r in tools):
        return False
    if check == "ledger_steps":
        return (
            len(runs) == 3
            and [r["run"] for r in tools] == runs
            and [r["name"] for r in tools]
            == ["start_batch", "read_ledger", "finish_batch"]
        )
    sessions = [r["session"] for r in rows if r["event"] == "session"]
    return (
        len(sessions) == 2
        and sessions[0] != sessions[1]
        and len(runs) == 2
        and all(r["session"] == sessions[1] and r["run"] == runs[1] for r in tools)
        and all(a["turn"] < b["turn"] for a, b in zip(tools, tools[1:]))
    )


def context_stats(trace, scores, status, suite):
    requests = 0
    early = late = False
    for r in trace.rows:
        if r["event"] == "request" and r["source"] == "main":
            requests += 1
        elif r["event"] == "compression_end" and r["after"] is not None:
            r["main_before"] = requests
            early |= requests == 0
            late |= requests > 0
    trace.counts.update(
        dict(
            context_trials=1,
            before_first=int(early),
            mid_task=int(late),
            after_compression_success=int((early or late) and status == "success"),
        )
    )
    if suite == "e3c":
        passed = {s.id for s in scores if s.passed}
        trace.counts.update(
            dict(
                retention_trials=int(late),
                fact_retained=int(late and "step_order" in passed and "code" in passed),
                constraint_retained=int(
                    late and "step_order" in passed and "limit" in passed
                ),
                repeat_effects=max(
                    0,
                    sum(
                        r["event"] == "tool"
                        and r["name"] == "start_batch"
                        and r["executed"]
                        for r in trace.rows
                    )
                    - 1,
                ),
            )
        )
