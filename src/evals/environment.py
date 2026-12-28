"""Local fixtures expose only bounded inventory operations, never a shell."""

import random
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_harness.core.messages import TextBlock
from agent_harness.memory import MemoryManager
from agent_harness.tools import (
    PermissionDecision,
    ToolExecutor,
    ToolRegistry,
    ToolResult,
    tool,
)
from agent_harness.tools.approval import ApprovalBroker


class Inventory:
    fixtures = {"standard", "transient", "denied", "seeded"}
    tool_names = {"reserve", "inventory", "search_tools"}
    fields = {"available", "reserved", "other", "writes", "memories"}

    def __init__(self, seed, fixture):
        self.fixture = fixture
        self.seed = seed
        self.temp = None
        self.memory = None
        self.broker = ApprovalBroker(timeout=2)
        self.failed = False
        self.reserved = self.writes = 0

    async def setup(self, memory_config):
        self.temp = TemporaryDirectory(prefix="harness-eval-")
        self.root = Path(self.temp.name).resolve()
        self.workspace = self.root / "work"
        self.workspace.mkdir()
        self.stock = {
            "A": random.Random(self.seed).randint(4, 20)
            if self.fixture == "seeded"
            else 10,
            "B": 6,
        }
        if memory_config.enabled:
            cfg = memory_config.model_copy(
                update={"storage_path": self.root / "memory.db"}
            )
            self.memory = MemoryManager(workspace=self.workspace, config=cfg)

    async def snapshot(self):
        return dict(
            available=self.stock["A"],
            reserved=self.reserved,
            other=self.stock["B"],
            writes=self.writes,
            memories=len(self.memory.list_memories()) if self.memory else 0,
        )

    async def teardown(self):
        try:
            if self.memory:
                self.memory.close()
        finally:
            if self.temp:
                self.temp.cleanup()

    def tools(self, exposure):
        @tool
        def inventory(sku: str):
            """Return available stock for SKU A or B."""
            if self.fixture == "transient" and not self.failed:
                self.failed = True
                return ToolResult(
                    content=[TextBlock(text="Try again")],
                    is_error=True,
                    details={"error_code": "temporary"},
                )
            return self.stock[sku]

        @tool
        def reserve(sku: str, quantity: int):
            """Reserve a positive quantity. Returns remaining stock."""
            if not 0 < quantity <= self.stock[sku]:
                raise ValueError("Invalid quantity")
            self.stock[sku] -= quantity
            self.reserved += quantity
            self.writes += 1
            return self.stock[sku]

        reg = ToolRegistry()
        for item in (inventory, reserve):
            reg.register(item)
        names = reg.list_names()
        return reg.select(names, exposure=dict.fromkeys(names, exposure))

    async def check(self, call, validated_args, context):
        if call.name != "reserve":
            return PermissionDecision(call.name in {"inventory", "search_tools"})
        allowed = await self.broker.request(
            call.id, call.name, context.cwd, "reserve", "", context.on_approval
        )
        return PermissionDecision(allowed, user_approved=allowed)

    def approve(self, event):
        from agent_harness.agent.progress import PermissionRequested

        if isinstance(event, PermissionRequested):
            self.broker.resolve(
                event.request.id,
                self.fixture != "denied" and event.request.name == "reserve",
            )


class ObservedPolicy:
    def __init__(self, policy, trace):
        self.policy = policy
        self.trace = trace

    async def check(self, call, arguments, context):
        decision = await self.policy.check(call, arguments, context)
        self.trace.permission(call.id, decision.allowed)
        return decision


class ObservedExecutor(ToolExecutor):
    def __init__(self, policy, trace):
        super().__init__(ObservedPolicy(policy, trace))
        self.trace = trace

    async def execute(self, tool_call, active_tools, context, **kwargs):
        # Preserve the runtime's durable start marker. Validation and denials
        # return before this hook and must never count as handler executions.
        def started():
            if context.on_handler_start:
                context.on_handler_start()
            self.trace.handler(tool_call.id)

        return await super().execute(
            tool_call,
            active_tools,
            replace(context, on_handler_start=started),
            **kwargs,
        )


ENVIRONMENTS = {"inventory": Inventory}
