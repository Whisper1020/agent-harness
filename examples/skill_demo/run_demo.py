"""Run from the repository with python -m examples.skill_demo.run_demo."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_harness.agent import Agent, AgentConfig
from agent_harness.agent.progress import MessageCommitted
from agent_harness.core.messages import (
    AssistantMessage,
    TextBlock,
    ToolCallBlock,
    UserMessage,
)
from agent_harness.hooks import BeforeToolCallResult, ToolCallDecision
from agent_harness.llm.errors import ContextOverflow
from agent_harness.llm.events import StreamDoneEvent, StreamStartEvent
from agent_harness.llm.types import ContextPolicy, ModelConfig
from agent_harness.session import AgentSession, SessionManager
from agent_harness.skills import SkillRegistry
from agent_harness.tools import (
    ActiveToolSet,
    PermissionDecision,
    ToolContext,
    ToolExecutor,
)

ROOT = Path(__file__).parent / "skills"
MARK = "REVIEW_SKILL_ACTIVE"
MODEL = ModelConfig(provider="local", id="offline")


class Offline:
    def __init__(self, steps):
        self.steps = iter(steps)
        self.inputs = []

    async def stream(self, model, context, options):
        self.inputs.append(context)
        step = next(self.steps)
        if step == "overflow":
            raise ContextOverflow("capacity")
        if step:
            calls = [
                ToolCallBlock(
                    name="load_skill",
                    id=f"call-{len(self.inputs)}-{n}",
                    arguments={"name": name},
                )
                for n, name in enumerate(step)
            ]
            msg = AssistantMessage(content=calls, stop_reason="tool_calls")
        else:
            msg = AssistantMessage(content=[TextBlock(text="done")], stop_reason="stop")
        yield StreamStartEvent(message_id=msg.id)
        yield StreamDoneEvent(message=msg)

    async def complete(self, model, context, options):
        assert MARK not in context.model_dump_json()
        return AssistantMessage(
            content=[TextBlock(text="Earlier history")], stop_reason="stop"
        )


class Deny:
    async def check(self, call, args, ctx):
        return PermissionDecision(False)


def make(steps, deny=False, only=None):
    registry = SkillRegistry()
    registry.discover(ROOT)
    client = Offline(steps)
    agent = Agent(
        AgentConfig(model=MODEL, context=ContextPolicy(keep_recent_tokens=1)),
        client,
        ToolExecutor(Deny() if deny else None),
        ActiveToolSet([]),
        ToolContext(Path.cwd()),
    )
    agent.set_skills(registry.select(only))
    return agent, client


async def demo(tmp):
    review = "project-review"
    report = "text-report"
    a, c = make([None, [review], "overflow", [review, report], None])
    a.append_message(UserMessage(content=[TextBlock(text="background " * 300)]))
    assert (await a.run("plain")).completed
    assert (
        review in c.inputs[0].model_dump_json()
        and MARK not in c.inputs[0].model_dump_json()
    )
    print("Catalog: two skills, no instructions. Plain task: no skill.")
    seen = []

    def observe(event):
        if (
            isinstance(event, MessageCommitted)
            and event.message.role == "agent_tool_result"
        ):
            seen.append([s.name for s in a.active_skills])

    a.subscribe(observe)
    result = await a.run("review")
    assert result.completed and result.compaction_successes == 1
    assert seen == [[review], [review], [review, report]] and not a.active_skills
    assert (
        c.inputs[-1].model_dump_json().count(MARK) == 1
        and "TEXT_REPORT_ACTIVE" in c.inputs[-1].model_dump_json()
    )
    print("Automatic: loaded, compacted, repeated, added second skill, cleared.")
    for name, mode in [
        (review, "hook"),
        (review, "permission"),
        ("unknown", "unknown"),
        (report, "disabled"),
    ]:
        a, c = make([[name], None], mode == "permission", [review])
        if mode == "hook":
            a.register_hook(
                "before_tool_call",
                lambda e, c: BeforeToolCallResult(ToolCallDecision.BLOCK),
            )
        result = await a.run("test")
        assert (
            result.completed
            and result.new_messages[2].message.is_error
            and MARK not in c.inputs[-1].model_dump_json()
        )
        print(mode, result.new_messages[2].details["error_code"])
    a, c = make([None])
    a.set_model(MODEL.model_copy(update={"context_window": 32}))
    assert (
        await a.run("short", skill=review)
    ).stop_reason == "context_error" and not c.inputs
    print("Insufficient capacity: request stopped.")
    a, c = make([None])
    session = AgentSession(
        a, SessionManager(tmp / "home", tmp), lambda _: MODEL, "demo"
    )
    try:
        result = await a.run("review", skill=review)
        assert (
            result.completed
            and not result.tool_call_count
            and MARK in c.inputs[0].model_dump_json()
        )
        original = a.state.messages
        sid = session.manager.id
        session.command("/new", "")
        session.command("/resume", sid)
        assert a.state.messages == original and not a.active_skills
        print("Explicit: no synthetic tool call. Resume: snapshot unchanged.")
    finally:
        session.close()


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        asyncio.run(demo(Path(tmp)))
