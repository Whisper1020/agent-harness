"""Scenarios operate on user steps only. No evaluation data crosses this boundary."""

import asyncio
from dataclasses import dataclass

from agent_harness.agent import Agent, AgentConfig
from agent_harness.agent import progress as ev
from agent_harness.llm.types import RequestOptions
from agent_harness.memory import ExtractionConfig, MemoryConfig
from agent_harness.session import AgentSession, SessionManager
from agent_harness.tools import ToolContext

from .environment import ObservedExecutor


def resolve(plan, trial):
    cfg = plan.config
    profile = next(p for p in cfg.profiles if p.name == trial.profile)
    case = plan.cases[trial.case_id]
    model = plan.models.select_model(cfg.model_alias)
    if cfg.window and cfg.window != model.context_window:
        model = model.model_copy(
            update=dict(
                context_window=cfg.window,
                effective_context_percent=None,
                auto_compact_percent=None,
            )
        )
    context = cfg.context.model_copy(update={"auto": profile.compression})
    agent = AgentConfig(
        model=model,
        context=context,
        tool_exposure=profile.tool_budget,
        max_turns=trial.budget.max_turns,
        request_options=RequestOptions(max_retries=0, timeout=120, max_tokens=8192)
        if cfg.mode == "live"
        else RequestOptions(max_retries=0),
    )
    read = case.allow_memory and profile.read_memory
    extract = case.allow_memory and profile.extract_memory
    memory = MemoryConfig(
        enabled=read or extract,
        use_memory=read,
        user_scope=False,
        retrieval_token_budget=profile.retrieval_tokens,
        extraction=ExtractionConfig(
            enabled=extract, auto_add=extract and profile.auto_add, batch_size=1
        ),
    )
    exposure = profile.exposure
    if cfg.suite == "e5" and case.fixture_id in ("snapshot", "discovered_denial"):
        exposure = "deferred"
    return exposure, agent, memory


def effective_config(exposure, config, memory, *, mode="mock"):
    return dict(
        metering="provider" if mode == "live" else "synthetic",
        exposure=exposure,
        model=config.model.model_dump(),
        context=config.context.model_dump(),
        tool_budget=config.tool_exposure.model_dump(),
        memory=memory.model_dump(exclude={"storage_path"}),
        max_turns=config.max_turns,
        request_options=config.request_options.model_dump(),
    )


def audit_history(manager, trace):
    """Verify the append-only Session projection independently of compaction."""
    from agent_harness.llm.history import validate_tool_history

    from .bfcl import fingerprint

    original = [getattr(m, "message", m) for m in manager.history_tail(0)]
    preset = next(e for e in trace.rows if e["event"] == "preset")
    history = original[: preset["messages"]]
    intact = (
        fingerprint([m.model_dump(exclude={"timestamp"}) for m in history])
        == preset["digest"]
    )
    tail = original[len(history) :]
    committed = [r["message_id"] for r in trace.rows if r["event"] == "committed"]
    observed = [r["call_id"] for r in trace.rows if r["event"] == "tool_end"]
    assistants = [m.id for m in tail if m.role == "assistant"]
    results = [m.tool_call_id for m in tail if m.role == "tool"]
    validate_tool_history(original)
    trace.add(
        "session_audit",
        original_messages=len(original),
        seed_intact=intact,
        assistant_ids=committed == assistants,
        tool_ids=observed == results,
        users=sum(m.role == "user" for m in tail),
    )


@dataclass(frozen=True)
class Driver:
    mode: str

    def validate(self, steps):
        if self.mode in ("single", "fault") and len(steps) != 1:
            raise ValueError("Single step required")
        if self.mode in ("multi", "cross", "resume", "project") and len(steps) < 2:
            raise ValueError("Multiple steps required")

    async def run(self, steps, env, exposure, config, client, alias):
        trace = client.trace
        sid = None
        if env.suite == "e5":
            from .fault import RECOVERY

            env.trace = trace
            if env.fixture in RECOVERY:
                sid = env.interrupted_session()
        answer = ""
        groups = [[s] for s in steps] if self.mode in ("cross", "resume") else [steps]
        if self.mode == "project":
            groups = [steps[:-1], steps[-1:]]
        for index, group in enumerate(groups):
            client.session_index = index
            if self.mode == "project" and index:
                await env.switch_project()
            agent = Agent(
                config,
                client,
                ObservedExecutor(env, trace),
                env.tools(exposure),
                ToolContext(env.workspace),
                memory_manager=env.memory,
                memory_tools=False,
                transform_context=env.filter
                if env.suite == "e5" and env.fixture == "filtered"
                else None,
            )
            if env.suite == "e5" and env.fixture == "filtered":
                from agent_harness.core.messages import TextBlock, UserMessage

                from .fault import SENTINEL

                agent.load_history([UserMessage(content=[TextBlock(text=SENTINEL)])])
            if env.suite == "e3":
                from .public import seed_history

                seed_history(agent, trace)
            manager = SessionManager(
                env.root / "sessions", env.workspace, session_id=sid
            )
            try:
                session = AgentSession(agent, manager, lambda _: config.model, alias)
            except BaseException:
                manager.close()
                raise
            trace.opened(manager.id, sid is not None)
            if self.mode == "resume":
                sid = manager.id
            agent.subscribe(env.approve)
            if env.suite == "e5":
                agent.subscribe(lambda event: env.inject(event, agent))

            snapshots = set()

            def observe(event):
                trace(event)
                if isinstance(event, ev.ModelProgress) and agent.memory_snapshot:
                    from agent_harness.llm.events import StreamStartEvent

                    if (
                        isinstance(event.event, StreamStartEvent)
                        and event.run_id not in snapshots
                    ):
                        snapshots.add(event.run_id)
                        snap = agent.memory_snapshot
                        trace.add(
                            "retrieval",
                            core=len(snap.core),
                            retrieved=len(snap.retrieved),
                            omitted=snap.omitted,
                            unavailable=snap.unavailable,
                        )

            try:
                if env.suite == "e5" and env.fixture in RECOVERY:
                    env.recover(agent)
                for prompt in group:
                    if trace.public:
                        trace.user_turn = trace.counts["runs"] + 1
                    try:
                        with trace.timed("agent"):
                            result = await agent.run(prompt, on_progress=observe)
                    except asyncio.CancelledError:
                        if (
                            env.suite == "e5"
                            and env.triggered
                            and not asyncio.current_task().cancelling()
                            and trace.stop == "cancelled"
                        ):
                            return ""
                        raise
                    if trace.public:
                        trace.add(
                            "user_turn_end",
                            answer=result.final_text or "",
                            state=(await env.snapshot())["state"],
                            stop=result.stop_reason,
                        )
                    answer = result.final_text or ""
                    if not result.completed or client.exhausted:
                        return answer
                    if session.scheduler:
                        with trace.timed("memory_wait"):
                            async with asyncio.timeout(120):
                                stats = await session.scheduler.wait_idle()
                            trace.add(
                                "scheduler_idle",
                                processed=stats.runs,
                                failures=stats.failures,
                                deferred=stats.deferred,
                                added=stats.added,
                            )
                        if stats.failures and not client.exhausted:
                            raise RuntimeError("Extraction failed")
                    if client.exhausted:
                        return answer
                if env.suite == "e3":
                    audit_history(manager, trace)
            finally:
                try:
                    await session.aclose()
                except Exception:
                    trace.cleanup_failed = True
                    raise
                finally:
                    if session.scheduler:
                        trace.memory(session.scheduler.stats)
        return answer


DRIVERS = {k: Driver(k) for k in ("single", "multi", "cross", "resume", "fault")}
