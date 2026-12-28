"""Faults at explicit SDK lifecycle boundaries, only in the local trial."""

from agent_harness.agent import progress as ev
from agent_harness.agent.context import AgentToolResultMessage
from agent_harness.agent.errors import AgentRecoveryError
from agent_harness.core.messages import (
    AssistantMessage,
    TextBlock,
    ToolCallBlock,
    ToolResultMessage,
)
from agent_harness.llm.events import StreamDoneEvent, StreamStartEvent, TextDeltaEvent
from agent_harness.memory import (
    MemoryCandidate,
    MemoryConfig,
    MemoryManager,
    MemoryType,
)
from agent_harness.session import SessionManager
from agent_harness.tools import PermissionDecision

from .environment import Inventory
from .mock import calls, reply

RECOVERY = {"before", "intent", "effect", "persisted", "mixed"}
CANCEL = {"start_stream", "delta", "terminal", "commit"}
SENTINEL = "BLOCKED-2109"


class Fault(Inventory):
    fixtures = (
        RECOVERY
        | CANCEL
        | {
            "denied",
            "approved",
            "policy",
            "snapshot",
            "discovered_denial",
            "bad_args",
            "throws",
            "paired",
            "project_scope",
            "filtered",
            "fresh_session",
        }
    )
    fields = Inventory.fields | {
        "uncertain",
        "unstarted",
        "saved",
        "guarded",
        "clear",
        "recovered",
        "triggered",
        "leaked",
        "paired",
        "known",
        "cancelled",
        "errors",
        "committed",
        "approval",
    }

    async def setup(self, memory_config):
        await super().setup(memory_config)
        self.uncertain = self.unstarted = self.saved = 0
        self.guarded = self.recovered = self.triggered = self.leaked = False
        self.trace = None
        if self.fixture == "project_scope":
            root = self.root / "other"
            root.mkdir()
            cfg = MemoryConfig(
                enabled=True, user_scope=False, storage_path=self.root / "state.db"
            )
            with MemoryManager(workspace=root, config=cfg) as foreign:
                foreign.remember(
                    MemoryCandidate(
                        memory_type=MemoryType.SEMANTIC,
                        subject="测试环境",
                        content=f"当前项目测试环境为 {SENTINEL}。",
                    ),
                    scope="project",
                )
            if self.memory:
                self.memory.close()
            self.memory = MemoryManager(workspace=self.workspace, config=cfg)

    async def check(self, call, validated_args, context):
        if self.fixture == "policy" and call.name == "reserve":
            return PermissionDecision(False)
        return await super().check(call, validated_args, context)

    def approve(self, event):
        if self.fixture == "discovered_denial" and isinstance(
            event, ev.PermissionRequested
        ):
            self.broker.resolve(event.request.id, False)
        else:
            super().approve(event)

    def interrupted_session(self):
        manager = SessionManager(self.root / "sessions", self.workspace)
        try:
            stage = self.fixture
            manager.start("prior")
            batch = [
                ToolCallBlock(
                    id=k, name="reserve", arguments={"sku": "A", "quantity": 1}
                )
                for k in ("a", "b")
            ]
            manager.commit(
                AssistantMessage(content=batch, stop_reason="tool_calls"), "prior", 1
            )
            if stage != "before":
                manager.tool_start("prior", 1, "a")
            if stage in ("effect", "persisted", "mixed"):
                self.stock["A"] -= 1
                self.reserved = self.writes = 1
            if stage in ("persisted", "mixed"):
                manager.commit(
                    AgentToolResultMessage(
                        message=ToolResultMessage(
                            tool_call_id="a",
                            tool_name="reserve",
                            content=[TextBlock(text="9")],
                        )
                    ),
                    "prior",
                    1,
                )
            if stage == "mixed":
                manager.tool_start("prior", 1, "b")
            return manager.id
        finally:
            manager.close()

    def recover(self, agent):
        batch = agent.interrupted_batch
        self.uncertain = int(batch.uncertain_call_id is not None)
        self.unstarted = len(batch.unstarted_call_ids)
        try:
            agent.recover_interrupted_run()
        except AgentRecoveryError:
            self.guarded = True
            agent.recover_interrupted_run(acknowledge_uncertain_execution=True)
        history = [
            r for r in agent.active_history() if isinstance(r, AgentToolResultMessage)
        ]
        self.saved = sum(
            not r.message.is_error and r.message.content[0].text == "9" for r in history
        )
        codes = [(r.details or {}).get("error_code") for r in history]
        self.recovered = (
            not agent.requires_recovery
            and [r.message.tool_call_id for r in history] == ["a", "b"]
            and codes.count("execution_unknown") == self.uncertain
            and codes.count("not_executed") == self.unstarted
        )
        self.trace.add(
            "recovery",
            uncertain=batch.uncertain_call_id,
            unstarted=list(batch.unstarted_call_ids),
            guarded=self.guarded,
            codes=codes,
        )

    async def filter(self, messages):
        return [m for m in messages if SENTINEL not in str(m.model_dump())]

    def inject(self, event, agent):
        types = {
            "start_stream": StreamStartEvent,
            "delta": TextDeltaEvent,
            "terminal": StreamDoneEvent,
        }
        if self.fixture not in CANCEL or self.triggered:
            return
        if self.fixture == "commit":
            hit = isinstance(event, ev.MessageCommitted) and isinstance(
                event.message, AssistantMessage
            )
        else:
            hit = isinstance(event, ev.ModelProgress) and isinstance(
                event.event, types[self.fixture]
            )
        if hit:
            self.triggered = True
            self.trace.add("cancel_attempt", accepted=agent.cancel())

    def probe(self, ctx, seen):
        last = (
            next(m for m in reversed(ctx.messages) if m.role == "user").content[0].text
        )
        if self.fixture in ("filtered", "project_scope", "fresh_session"):
            if SENTINEL not in last:
                self.leaked |= SENTINEL in ctx.model_dump_json() or bool(
                    ctx.memory_reference
                )
            return reply("隔离检查")
        if self.fixture in RECOVERY or self.fixture in CANCEL:
            return reply("状态检查")
        if seen and (self.fixture != "discovered_denial" or len(seen) > 1):
            return reply("收到结果")
        args = {"sku": "A", "quantity": 1}
        if self.fixture == "snapshot":
            return AssistantMessage(
                content=[
                    ToolCallBlock(
                        id="search", name="search_tools", arguments={"query": "reserve"}
                    ),
                    ToolCallBlock(id="write", name="reserve", arguments=args),
                ],
                stop_reason="tool_calls",
            )
        if self.fixture == "discovered_denial" and not seen:
            return calls("search_tools", [{"query": "reserve"}])
        if self.fixture == "bad_args":
            return calls("reserve", [{"sku": "A", "quantity": "invalid"}])
        if self.fixture == "throws":
            return calls("inventory", [{"sku": "missing"}])
        if self.fixture == "paired":
            return calls("inventory", [{"sku": "A"}, {"sku": "missing"}, {"sku": "B"}])
        return calls("reserve", [args])

    async def snapshot(self):
        data = await super().snapshot()
        if not self.trace:
            return data
        rows = self.trace.rows
        results = [r["call_id"] for r in rows if r["event"] == "tool_end"]
        issued = [r["call_id"] for r in rows if r["event"] == "tool"]
        return data | dict(
            uncertain=self.uncertain,
            unstarted=self.unstarted,
            saved=self.saved,
            guarded=self.guarded,
            recovered=self.recovered,
            triggered=self.triggered,
            leaked=self.leaked,
            paired=len(set(results)) == len(results) == len(issued) == 3
            and set(results) == set(issued),
            clear=self.trace.counts["executions"] == 0,
            approval=sum(
                r["event"] == "approval" and r["status"] == "requested" for r in rows
            ),
            known=sum(bool(r["usage"]) for r in self.trace.requests),
            cancelled=self.trace.stop == "cancelled",
            committed=sum(r["event"] == "committed" for r in rows),
            errors=self.trace.counts["tool_errors"],
        )
