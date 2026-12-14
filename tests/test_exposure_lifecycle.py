"""Commit boundary, lifecycle and compaction regressions."""

import asyncio
from dataclasses import replace

import pytest

from agent_harness.agent import AgentToolResultMessage
from agent_harness.agent.errors import PersistenceError
from agent_harness.agent.progress import (
    MessageCommitted,
    PermissionRequested,
    ToolCallEnd,
    ToolCallStart,
    TurnEnd,
)
from agent_harness.hooks import BeforeToolCallResult, ToolCallDecision
from agent_harness.llm.errors import ContextOverflow, ModelRequestError
from agent_harness.llm.types import RequestOptions
from agent_harness.tools import ActiveToolSet, ToolContext, ToolExecutor, tool
from agent_harness.tools.approval import ApprovalBroker
from agent_harness.tools.builtins import Builtins
from agent_harness.tools.exposure import RunExposure
from tests.test_agent_runtime import batch, call, setup
from tests.test_context_management import fixture_agent, seed
from tests.test_session import attach
from tests.test_tool_exposure import (
    DEFER,
    SEARCH,
    end,
    item,
    names,
    results,
    search,
    wire,
)

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("when", ["start", "committed", "other", "boundary"])
async def test_cancel_search_batch(when):
    a, c = setup([batch(search(), call("late")), end()], tools=[DEFER])

    def observe(e):
        if (
            (when == "start" and isinstance(e, ToolCallStart))
            or (
                when == "committed"
                and isinstance(e, MessageCommitted)
                and isinstance(e.message, AgentToolResultMessage)
            )
            or (when == "other" and isinstance(e, ToolCallEnd))
            or (when == "boundary" and isinstance(e, TurnEnd))
        ):
            a.cancel()

    with pytest.raises(asyncio.CancelledError):
        await a.run("x", on_progress=observe)
    assert (
        not a.exposure_status.loaded
        and not a.exposure_status.pending
        and not a.exposure_status.schema_tokens
    )
    if a.requires_recovery:
        a.recover_interrupted_run(acknowledge_uncertain_execution=True)
    await a.run("next")
    assert len(c.contexts) == 2 and names(c.contexts[-1]) == [SEARCH]


async def test_durable_failure(monkeypatch):
    a, c = setup([batch(search()), end()], tools=[DEFER])
    original = a._history.commit

    def reject(msg, *args):
        if isinstance(msg, AgentToolResultMessage):
            assert not a.exposure_status.pending
            raise PersistenceError("write failed")
        original(msg, *args)

    with monkeypatch.context() as mp:
        mp.setattr(a._history, "commit", reject)
        with pytest.raises(PersistenceError):
            await a.run("x")
    assert a.requires_recovery and not a.exposure_status.pending
    a.recover_interrupted_run(acknowledge_uncertain_execution=True)
    await a.run("next")
    assert names(c.contexts[-1]) == [SEARCH]


async def test_handler_failure_and_forgery(monkeypatch):
    @tool
    def pretend():
        return {"scheduled_tools": [{"name": "multiply"}]}

    async def faulty(self, *args):
        await original(self, *args)
        raise RuntimeError("after creating a proposal")

    original = RunExposure._search
    monkeypatch.setattr(RunExposure, "_search", faulty)
    a, c = setup(
        [batch(search(), call("b", "pretend", {})), end()], tools=[DEFER, pretend]
    )
    result = await a.run("x")
    assert (
        results(result)[0].message.is_error and not results(result)[1].message.is_error
    )
    assert names(c.contexts[-1]) == ["pretend", SEARCH]


@pytest.mark.parametrize("stop", ["max_turns", "model_error"])
async def test_cleanup(stop):
    steps = [batch(search())]
    if stop == "model_error":
        steps.append(ModelRequestError("error"))
    a, c = setup([*steps, end()], tools=[DEFER], turns=1 if stop == "max_turns" else 3)
    assert (await a.run("test")).stop_reason == stop
    assert not a.exposure_status.loaded and not a.exposure_status.pending
    await a.run("next")
    assert names(c.contexts[-1]) == [SEARCH]


@pytest.mark.parametrize("blocked", [SEARCH, "multiply"])
async def test_hook(blocked):
    a, c = setup([batch(search()), batch(call()), end()], tools=[DEFER])
    a.register_hook(
        "before_tool_call",
        lambda e, c: (
            BeforeToolCallResult(ToolCallDecision.BLOCK, "policy")
            if e.tool_name == blocked
            else None
        ),
    )
    r = await a.run("test")
    assert (
        results(r)[0 if blocked == SEARCH else 1].details["error_code"]
        == "hook_blocked"
    )
    assert results(r)[1].message.is_error


@pytest.mark.parametrize("decision", ["allow", "deny", "expired"])
async def test_approval_does_not_transfer(tmp_path, monkeypatch, decision):
    monkeypatch.chdir(tmp_path)
    policy = Builtins(tmp_path, broker=ApprovalBroker())
    policy.extension_tools = {"action"}
    active = True
    calls = []

    @tool(exposure="deferred")
    def action():
        calls.append(1)
        return "changed"

    a, c = setup(
        [batch(search(query="action")), batch(call("e", "action", {})), end()],
        tools=[replace(action, available=lambda: active)],
        executor=ToolExecutor(policy),
    )
    requested = []

    def approve(e):
        nonlocal active
        if isinstance(e, PermissionRequested):
            requested.append(e.request.name)
            active = decision != "expired"
            policy.broker.resolve(e.request.id, decision != "deny")

    r = await a.run("go", on_progress=approve)
    assert requested == ["action"] and bool(calls) == (decision == "allow")
    assert results(r)[1].message.is_error == (decision != "allow")
    if decision == "expired":
        assert results(r)[1].details["error_code"] == "not_executed"


async def test_fake_search_name_no_permission(tmp_path):
    fake = item(SEARCH).with_exposure("direct")
    r = await ToolExecutor(Builtins(tmp_path, mode="auto-approve")).execute(
        call("fake", SEARCH, {}), ActiveToolSet([fake]), ToolContext(tmp_path)
    )
    assert r.details["error_code"] == "permission_denied"


async def test_stale_before_apply():
    live = True
    a, c = setup(
        [batch(search()), batch(call()), end()],
        tools=[replace(DEFER, available=lambda: live)],
    )

    def change(e):
        nonlocal live
        if isinstance(e, TurnEnd):
            live = False

    r = await a.run("go", on_progress=change)
    assert not c.contexts[1].tools and results(r)[1].message.is_error


async def test_steer_and_follow():
    a, c = setup([batch(search()), end(), batch(call("follow")), end()], tools=[DEFER])

    def queue(e):
        if isinstance(e, ToolCallStart) and not a.exposure_status.loaded:
            a.steer("keep")
            a.follow_up("use it")

    r = await a.run("go", on_progress=queue)
    assert (
        r.completed
        and len(c.contexts) == 4
        and all("multiply" in names(ctx) for ctx in c.contexts[1:])
    )
    assert not results(r)[-1].message.is_error


async def test_resume_tree_fork(tmp_path):
    s, _ = attach(tmp_path, [batch(search()), batch(call()), end()], tools=[DEFER])
    try:
        await s.agent.run("use")
        sid = s.manager.id
        head = s.manager.head
    finally:
        s.close()
    s, c = attach(tmp_path, [end(), end(), end()], sid=sid, tools=[DEFER])
    try:
        assert not c.contexts and "scheduled_tools" in str(s.agent.state.messages)
        await s.agent.run("resumed")
        s.command("/tree", head)
        await s.agent.run("branch")
        s.command("/fork", head)
        await s.agent.run("fork")
        assert len(c.contexts) == 3 and all(
            names(ctx) == [SEARCH] for ctx in c.contexts
        )
    finally:
        s.close()


async def test_overflow_compaction_lifetime():
    a, c, summaries = fixture_agent(
        [batch(search()), ContextOverflow("full"), batch(call("ok")), end()]
    )
    a.set_active_tools(ActiveToolSet([DEFER]))
    seed(a)
    r = await a.run("go")
    assert r.completed and len(summaries) == 1 and not summaries[0].tools
    for ctx in c.contexts[1:]:
        assert names(ctx) == [SEARCH, "multiply"]
        assert len(wire(ctx, RequestOptions(), "sol")["tools"]) == 2


async def test_final_budget_after_search():
    a, c, _ = fixture_agent(
        [batch(search(query="large"))], window=1500, auto=False, margin=0
    )
    a.set_active_tools(ActiveToolSet([item("large", "large " * 1200)]))
    r = await a.run("test")
    assert r.stop_reason == "context_error" and len(c.contexts) == 1
    assert "scheduled_tools" in results(r)[0].message.content[0].text
