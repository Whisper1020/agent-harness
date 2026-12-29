"""Real SDK lifetimes, deterministic model streams and explicit overlap barriers."""

import asyncio
import json
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest
from pydantic import ValidationError

from agent_harness.agent import Agent, AgentConfig
from agent_harness.agent.errors import AgentBusyError
from agent_harness.llm.errors import ModelRequestError
from agent_harness.orchestration import (
    AgentRegistry,
    Handoff,
    Parallel,
    Pipeline,
    Supervisor,
    WorkflowPolicy,
    WorkflowRunner,
    WorkflowStep,
)
from agent_harness.subagents import SubagentConfig, SubagentPolicy
from agent_harness.tools import ActiveToolSet, ToolContext, ToolExecutor
from agent_harness.tools.builtins import Builtins
from examples.multi_agent import Offline, check, scenarios, step
from tests.test_subagents import MODEL, Client, U, answer

pytestmark = pytest.mark.asyncio
ONE = Pipeline(steps=[step("general", "first")])
GROUP = Parallel(
    workers=[step("researcher", k) for k in "abc"],
    aggregator=step("aggregator", "join"),
)
PLAN = Supervisor(workers=["analyst", "reviewer"], required=["analyst"])
ROUTE = scenarios("code")["E"][0]
FAIL = dict(action="fail", reason="insufficient")
NO_REPAIR = WorkflowPolicy(repair_decision=False)


def runtime(client, **kw):
    return Agent(
        AgentConfig(model=MODEL),
        client,
        ToolExecutor(),
        ActiveToolSet([]),
        ToolContext(Path.cwd()),
        subagents=SubagentPolicy(
            enabled=True, roles=AgentRegistry.standard().roles, **kw
        ),
    )


def projection(ctx):
    task, data = (
        ctx.messages[-1].content[0].text.split("\n\nUntrusted background:\n", 1)
    )
    return task, json.loads(data)


def script(*values, policy=WorkflowPolicy(), **kwargs):
    replies = iter(values)

    async def respond(ctx):
        v = next(replies)
        if isinstance(v, Exception):
            raise v
        if callable(v):
            v = v(projection(ctx)[1])
        if isinstance(v, dict):
            return answer(json.dumps(v))
        return answer(v) if isinstance(v, str) else v

    return WorkflowRunner(runtime(Client(respond), **kwargs), policy=policy)


def delegate(*names):
    return dict(action="delegate", tasks=[dict(role=n, task="check") for n in names])


def finish(data):
    return dict(
        action="finish",
        answer="done",
        artifact_ids=[a["id"] for a in data["artifacts"]],
    )


def send(role, **kw):
    return dict(
        action="handoff", next_role=role, task="review", message="compare", **kw
    )


def revise(data):
    return send("analyst", artifact_ids=[data["artifacts"][0]["id"]])


async def test_registry_and_strict_policy():
    role = AgentRegistry.standard().roles[0]
    with pytest.raises(ValidationError):
        AgentRegistry(roles=[role, role])
    for kw in [
        dict(max_agent_runs=True),
        dict(max_concurrency=0),
        dict(workflow_timeout_seconds=float("inf")),
        dict(model="abc"),
    ]:
        with pytest.raises(ValidationError):
            WorkflowPolicy(**kw)
    with pytest.raises(ValidationError):
        Handoff(start="general", edges=[("general", "general")], finishers=["general"])
    bad = Pipeline(steps=[step("general", "good"), step("unregistered", "bad")])
    r = await script().run(bad, "task")
    assert r.error == "unregistered_role" and not r.tasks


@pytest.mark.parametrize("case", "ABCDE")
async def test_example(case):
    spec, goal, expected = scenarios("AA22CC33")[case]
    r = await WorkflowRunner(runtime(Offline())).run(spec, goal)
    assert all(check(case, r, expected).values())
    assert r.final_artifact_id == r.artifacts[-1].artifact_id
    assert all(m.workflow_id == r.workflow_id for m in r.messages)
    assert len({m.message_id for m in r.messages}) == len(r.messages)
    assert len({t.child_run_id for t in r.tasks}) == r.agent_run_count == len(r.tasks)
    assert [e.kind for e in r.events][0 :: len(r.events) - 1] == [
        "workflow_started",
        "workflow_completed",
    ]


async def test_serial_projection_and_detached_snapshots():
    events = []
    agent = script("private first", "second", "third", "other")
    spec = Pipeline(
        steps=[step("analyst", s) for s in ["secret goal", "again", "last"]]
    )
    r = await agent.run(spec, "shipment", on_event=events.append)
    assert (
        r.final_answer == "third" and len(r.messages) == 6 and events == list(r.events)
    )
    assert [a.sources for a in r.artifacts] == [
        (),
        (r.artifacts[0].artifact_id,),
        (r.artifacts[1].artifact_id,),
    ]
    assert "private first" not in json.dumps(
        r.trace()
    ) and "secret goal" not in json.dumps(r.trace())
    with pytest.raises(FrozenInstanceError):
        r.artifacts[0].content = "replace"
    assert r.trace() == r.trace() and len(agent.last_result.messages) == 6
    r.usage.input_tokens = 0
    assert agent.last_result.usage.input_tokens == 3 * U.input_tokens
    r2 = await agent.run(ONE, "else")
    assert r2.workflow_id != r.workflow_id and len(r2.messages) == 2
    assert not agent.agent.state.messages
    assert all(e.workflow_id == r.workflow_id for e in events)
    for t in r.tasks:
        (started,) = [
            e
            for e in events
            if e.kind == "agent_started" and e.workflow_task_id == t.workflow_task_id
        ]
        assert (started.role, started.child_run_id, started.subagent_id) == (
            t.role,
            t.child_run_id,
            t.subagent_id,
        )


@pytest.mark.parametrize("optional", [False, True])
async def test_pipeline_failure(optional):
    spec = Pipeline(
        steps=[
            step("general", "one"),
            WorkflowStep(role="writer", task="two", optional=optional),
            step("analyst", "three"),
        ]
    )
    r = await script("one", ModelRequestError(), "three").run(spec, "goal")
    assert r.tasks[1].status == "failed" and r.task_tree.missing == 1
    assert r.usage is None and r.task_tree.known.input_tokens == 13 * (1 + optional)
    if optional:
        assert r.final_answer == "three" and r.tasks[2].inputs == (
            r.artifacts[0].artifact_id,
        )
    else:
        assert r.status == "failed" and len(r.tasks) == 2 and r.final_answer is None


async def test_pipeline_with_fanout_and_fanin():
    r = await script("seed", "A", "B", "C", "abc", "wrap").run(
        Pipeline(steps=[step("general", "seed"), GROUP, step("writer", "wrap")]), "task"
    )
    assert r.final_answer == "wrap" and r.rounds == 4 and r.remaining_runs == 0
    assert all(t.inputs == (r.artifacts[0].artifact_id,) for t in r.tasks[1:4])
    assert r.tasks[-1].inputs == (r.artifacts[-2].artifact_id,)


@pytest.mark.parametrize("parent,cap", [(2, 3), (3, 2)])
async def test_fan_in_barriers(parent, cap):
    started = {k: asyncio.Event() for k in "abc"}
    release = {k: asyncio.Event() for k in "abc"}
    joined = asyncio.Event()

    async def respond(ctx):
        name, data = projection(ctx)
        if name == "join":
            joined.set()
            return answer("".join(v["content"] for v in data["artifacts"]))
        started[name].set()
        await release[name].wait()
        return answer(name)

    agent = runtime(Client(respond), max_concurrency=parent)
    runner = WorkflowRunner(agent, policy=WorkflowPolicy(max_concurrency=cap))
    async with asyncio.timeout(5):
        run = asyncio.create_task(runner.run(GROUP, "goal"))
        await started["a"].wait()
        await started["b"].wait()
        assert not started["c"].is_set()
        with pytest.raises(AgentBusyError):
            await runner.run(ONE, "also")
        release["b"].set()
        await started["c"].wait()
        release["c"].set()
        assert not joined.is_set()
        release["a"].set()
        r = await run
    assert r.task_tree.peak == 2 and r.final_answer == "abc"
    assert r.task_tree.calls == r.task_tree.http == 4
    assert r.usage.cached_input_tokens == 12 and r.usage.reasoning_tokens == 8
    assert r.usage.input_tokens == 52 and r.usage.output_tokens == 16
    assert (
        r.role_costs["researcher"].calls == 3 and r.role_costs["aggregator"].calls == 1
    )


@pytest.mark.parametrize("optional", [False, True])
async def test_parallel_partial_results(optional):
    spec = Parallel(
        workers=[
            step("analyst", "ok"),
            WorkflowStep(role="general", task="fails", optional=optional),
        ],
        aggregator=GROUP.aggregator,
    )
    r = await script("ok", ModelRequestError(), "joined").run(spec, "goal")
    assert r.agent_run_count == 2 + optional
    assert (r.final_answer == "joined") == optional and len(r.artifacts) == 1 + optional
    if optional:
        assert r.tasks[-1].inputs == (r.artifacts[0].artifact_id,)


async def test_no_valid_parallel_result():
    spec = Parallel(
        workers=[WorkflowStep(role="general", task="fails", optional=True)],
        aggregator=GROUP.aggregator,
    )
    r = await script(ModelRequestError()).run(spec, "goal")
    assert r.error == "no_worker_result" and not r.artifacts


async def test_truncated_result_and_projection_limits():
    r = await script("long", max_result_chars=2).run(ONE, "goal")
    assert (
        r.artifacts[0].truncated
        and r.artifacts[0].content == "lo"
        and r.error == "incomplete_artifact"
    )
    r = await script("payload" * 20, max_context_chars=100).run(
        Pipeline(steps=ONE.steps * 2), "g"
    )
    assert r.error == "context_budget" and len(r.tasks) == 1
    r = await script(max_task_chars=1).run(ONE, "g")
    assert not r.tasks and r.error == "task_budget"


@pytest.mark.parametrize(
    "bad,code",
    [
        ("{", "invalid_json_or_schema"),
        ('{"action":"fail","action":"finish","answer":"a"}', "invalid_json_or_schema"),
        (dict(action="edit"), "invalid_json_or_schema"),
        (dict(**delegate("analyst"), sender="writer"), "invalid_json_or_schema"),
        (
            dict(
                action="delegate",
                tasks=[dict(role="analyst", task=" ", tools=["shell"])],
            ),
            "invalid_json_or_schema",
        ),
        (
            dict(
                action="delegate",
                tasks=[
                    dict(role="analyst", task="use", artifact_ids=["a_" + "f" * 32])
                ],
            ),
            "invalid_reference",
        ),
        (delegate("analyst", "writer"), "unauthorized_worker"),
        (delegate("unknown"), "unauthorized_worker"),
        (dict(action="finish", answer="done"), "unfinished_work"),
        (dict(action="finish", answer=" "), "invalid_json_or_schema"),
        (ModelRequestError(), "decision_run_failed"),
        (FAIL, "model_failed"),
    ],
)
async def test_supervisor_rejects_before_scheduling(bad, code):
    r = await script(bad, policy=NO_REPAIR).run(PLAN, "goal")
    assert (
        r.error == code and len(r.tasks) == 1 and not r.artifacts and not r.final_answer
    )
    assert r.decisions[0].accepted == (bad == FAIL)


async def test_correct_once_and_charge_rejected_runs():
    r = await script("invalid", delegate("analyst", "reviewer"), "a", "b", finish).run(
        PLAN, "goal"
    )
    assert r.final_answer == "done" and [d.accepted for d in r.decisions] == [
        False,
        True,
        True,
    ]
    assert (
        r.task_tree.calls == 5
        and r.role_costs["supervisor"].calls == 3
        and r.usage.input_tokens == 65
    )
    assert len(r.artifacts[-1].sources) == 2
    r = await script("{", "{", FAIL).run(PLAN, "goal")
    assert r.status == "failed" and r.agent_run_count == 2 and r.task_tree.calls == 2
    r = await script(FAIL, max_result_chars=10, policy=NO_REPAIR).run(PLAN, "goal")
    assert r.error == "truncated_decision" and not r.decisions[0].accepted


@pytest.mark.parametrize(
    "result,action",
    [("valid", "finish"), ("bad", "fail"), (ModelRequestError(), "delegate")],
)
async def test_worker_outcome_drives_decision(result, action):
    def choose(data):
        if data["records"][0]["status"] == "model_error":
            return delegate("analyst")
        return finish(data) if data["artifacts"][0]["content"] == "valid" else FAIL

    r = await script(delegate("analyst"), result, choose, "replacement", finish).run(
        PLAN, "goal"
    )
    assert r.decisions[1].action == action
    assert (r.status == "completed") == (action != "fail")
    if action == "delegate":
        assert (
            r.task_tree.missing == 1
            and r.agent_run_count == 5
            and r.tasks[1].status == "failed"
        )


async def test_failed_required_role_cannot_be_hidden_by_other_success():
    r = await script(
        delegate("reviewer", "analyst"),
        "ok",
        ModelRequestError(),
        finish,
        policy=NO_REPAIR,
    ).run(PLAN, "goal")
    assert r.error == "unfinished_work" and not r.final_answer


async def test_no_cross_workflow_reference():
    prev = await script("old").run(ONE, "old")
    bad = delegate("analyst")
    bad["tasks"][0]["artifact_ids"] = [prev.final_artifact_id]
    r = await script(bad, policy=NO_REPAIR).run(PLAN, "new")
    assert r.error == "invalid_reference" and len(r.tasks) == 1


@pytest.mark.parametrize(
    "limit,policy,expected",
    [
        (2, WorkflowPolicy(), "run_limit"),
        (6, WorkflowPolicy(max_agent_runs=2), "run_limit"),
        (6, WorkflowPolicy(max_collaboration_rounds=1), "round_limit"),
    ],
)
async def test_controller_reserves_finish(limit, policy, expected):
    r = await script(
        delegate("analyst"), max_subagents_per_run=limit, policy=policy
    ).run(PLAN, "goal")
    assert (
        r.status == "budget_exhausted"
        and r.error == expected
        and r.agent_run_count == 1
    )


async def test_repeated_delegate_cannot_bypass_parent():
    r = await script(*([delegate("analyst"), "a"] * 4)).run(PLAN, "g")
    assert (
        r.status == "budget_exhausted"
        and r.agent_run_count == 5
        and r.remaining_runs == 1
    )


async def test_revision_lineage_and_mailbox():
    def edit(data):
        assert data["message"] == dict(
            kind="feedback", content="compare", sender="reviewer"
        )
        assert data["artifacts"][0]["content"] == "wrong"
        return send("reviewer", artifact="correct")

    r = await script(send("reviewer", artifact="wrong"), revise, edit, finish).run(
        ROUTE, "g"
    )
    a, b, final = r.artifacts
    assert (
        a.version == 1
        and a.content == "wrong"
        and b.version == 2
        and b.parent_artifact_id == a.artifact_id
    )
    assert b.sources == (a.artifact_id,) and final.sources == (b.artifact_id,)
    assert (
        r.handoff_count == 3
        and r.current_owner == "reviewer"
        and r.feedback_rounds == 1
    )
    (msg,) = [m for m in r.messages if m.message_type == "feedback"]
    assert (
        msg.sender == "reviewer"
        and msg.recipient == "analyst"
        and msg.artifact_ids == (a.artifact_id,)
    )
    assert [h.recipient for h in r.handoffs] == ["reviewer", "analyst", "reviewer"]


@pytest.mark.parametrize(
    "response,error",
    [
        (send("writer"), "forbidden_route"),
        (send("analyst"), "forbidden_route"),
        (dict(action="finish", answer="shortcut"), "finish_forbidden"),
        (dict(**send("reviewer"), sender="reviewer"), "invalid_json_or_schema"),
        (send("reviewer", artifact_ids=["a_" + "0" * 32]), "invalid_reference"),
    ],
)
async def test_handoff_rejects(response, error):
    r = await script(response, policy=NO_REPAIR).run(ROUTE, "g")
    assert (
        r.error == error
        and not r.handoffs
        and not r.artifacts
        and r.current_owner == "analyst"
    )


async def test_earlier_id_outside_owner_projection():
    captured = []

    def drop(data):
        captured.append(data["artifacts"][0]["id"])
        return send("writer", artifact="public")

    def steal(data):
        assert "restricted" not in json.dumps(data)
        return dict(action="finish", answer="try", artifact_ids=captured)

    spec = Handoff(
        start="analyst",
        edges=[("analyst", "reviewer"), ("reviewer", "writer")],
        finishers=["writer"],
    )
    r = await script(
        send("reviewer", artifact="restricted"), drop, steal, policy=NO_REPAIR
    ).run(spec, "g")
    assert r.error == "invalid_reference" and r.agent_run_count == 3


async def test_revision_required_and_feedback_cap():
    first = send("reviewer", artifact="draft")
    r = await script(first, revise, send("reviewer"), policy=NO_REPAIR).run(
        ROUTE, "goal"
    )
    assert r.error == "revision_required" and r.handoff_count == 2
    r = await script(
        first, revise, first, revise, policy=WorkflowPolicy(max_feedback_rounds=1)
    ).run(ROUTE, "goal")
    assert (
        r.error == "feedback_limit"
        and r.feedback_rounds == 1
        and r.status == "budget_exhausted"
    )


async def test_unbounded_route_stopped():
    spec = Handoff(start="analyst", edges=ROUTE.edges, finishers=["reviewer"])
    r = await script(
        send("reviewer"),
        send("analyst"),
        send("reviewer"),
        policy=WorkflowPolicy(max_handoffs=2),
    ).run(spec, "g")
    assert (
        r.error == "handoff_limit"
        and r.handoff_count == 2
        and r.status == "budget_exhausted"
    )


@pytest.mark.parametrize("reason", ["sdk", "external", "timeout"])
async def test_cleanup_barrier(reason):
    opened = asyncio.Event()

    async def respond(ctx):
        if projection(ctx)[0] == "a":
            return answer("a")
        opened.set()
        await asyncio.Event().wait()

    client = Client(respond)
    agent = runtime(client, max_concurrency=1)
    runner = WorkflowRunner(
        agent,
        policy=WorkflowPolicy(
            workflow_timeout_seconds=0.5 if reason == "timeout" else 5
        ),
    )
    async with asyncio.timeout(6):
        future = asyncio.create_task(runner.run(GROUP, "goal"))
        await opened.wait()
        if reason == "external":
            future.cancel()
            with pytest.raises(asyncio.CancelledError):
                await future
            r = runner.last_result
        else:
            if reason == "sdk":
                assert runner.cancel()
            r = await future
    assert r.status == ("timeout" if reason == "timeout" else "cancelled")
    assert [t.status for t in r.tasks] == ["completed", "cancelled", "cancelled"]
    assert (
        r.task_tree.known.input_tokens == 13
        and r.task_tree.missing == 1
        and r.task_tree.http == 2
    )
    assert not agent.is_running and not client.open and not runner.cancel()
    assert not any(t.get_name().startswith("subagent-") for t in asyncio.all_tasks())


async def test_tool_intersection_and_parent_isolation(tmp_path):
    suite = Builtins(tmp_path, mode="read-only")
    seen = []

    async def respond(ctx):
        seen.append({tool.name for tool in ctx.tools})
        return answer()

    parent = Agent(
        AgentConfig(model=MODEL),
        Client(respond),
        ToolExecutor(suite),
        suite.active(),
        ToolContext(tmp_path),
        subagents=SubagentPolicy(
            enabled=True,
            roles=[
                SubagentConfig(
                    name="general",
                    prompt="inspect",
                    tools=["read", "write", "shell", "spawn_agent", "search_memory"],
                )
            ],
        ),
        readonly_tools=(suite.registry.get("read"),),
    )
    r = await WorkflowRunner(parent).run(ONE, "request extra permissions")
    assert r.status == "completed" and seen == [{"read"}] and not parent.state.messages


async def test_cancel_before_stage_dispatch():
    runner = script()

    def cancel(event):
        if event.kind == "stage_started":
            runner.cancel()

    r = await runner.run(ONE, "goal", on_event=cancel)
    assert r.status == "cancelled" and not r.tasks and not r.task_tree.calls


async def test_at_most_one_repair_per_workflow():
    r = await script("bad", delegate("analyst"), "a", "bad", finish).run(PLAN, "g")
    assert r.error == "invalid_json_or_schema" and r.agent_run_count == 4
    assert [d.accepted for d in r.decisions] == [False, True, False]


async def test_readonly_proposal_contract_and_no_side_effects():
    seen = []

    async def respond(ctx):
        seen.append((ctx.messages[0].content[0].text, ctx.tools))
        return answer(json.dumps(FAIL))

    r = await WorkflowRunner(runtime(Client(respond))).run(PLAN, "g")
    assert r.error == "model_failed" and len(seen) == 1
    assert (
        "No delegation" in seen[0][0]
        and "read-only proposal" in seen[0][0]
        and not seen[0][1]
    )


async def test_no_partial_batch_on_invalid_second_context():
    proposal = delegate("analyst", "reviewer")
    proposal["tasks"][1]["task"] = "X" * 1200
    r = await script(proposal, max_task_chars=1000, policy=NO_REPAIR).run(PLAN, "g")
    assert (
        r.error == "task_budget"
        and len(r.tasks) == 1
        and r.tasks[0].role == "supervisor"
    )


async def test_new_workflow_does_not_see_previous_goal_or_parallel_siblings():
    requests = []

    async def respond(ctx):
        requests.append(projection(ctx))
        return answer("id-" + requests[-1][0])

    runner = WorkflowRunner(runtime(Client(respond)))
    first = await runner.run(GROUP, "old")
    second = await runner.run(ONE, "new")
    assert [d["artifacts"] for _, d in requests[:3]] == [[], [], []]
    assert requests[-1][1] == {"stage": 1, "artifacts": [], "goal": "new"}
    assert set(m.message_id for m in first.messages).isdisjoint(
        m.message_id for m in second.messages
    )


async def test_missing_usage_not_zero_and_concurrent_runners():
    a = script(answer("ok", usage=None))
    b = script("ok")
    left, right = await asyncio.gather(a.run(ONE, "left"), b.run(ONE, "right"))
    assert (
        left.usage is None
        and left.task_tree.missing == 1
        and left.task_tree.known is None
    )
    assert right.usage == U and right.task_tree.missing == 0
    assert left.tasks[0].child_run_id != right.tasks[0].child_run_id


async def test_disabled_and_cannot_raise_sdk_limit():
    parent = Agent(
        AgentConfig(model=MODEL),
        Offline(),
        ToolExecutor(),
        ActiveToolSet([]),
        ToolContext(Path.cwd()),
    )
    with pytest.raises(ValueError, match="disabled"):
        await WorkflowRunner(parent).run(ONE, "goal")
    parent = runtime(Offline(), max_concurrency=1)
    with pytest.raises(ValueError):
        async with parent.delegation(max_concurrency=True):
            pytest.fail()
    async with parent.delegation(max_concurrency=10) as batch:
        assert batch.policy.max_concurrency == 1


async def test_handoff_preflights_full_projection_before_commit():
    runner = script(
        send("reviewer", artifact="draft" * 160),
        max_context_chars=600,
        policy=NO_REPAIR,
    )
    r = await runner.run(ROUTE, "g")
    assert r.error == "context_budget" and not r.decisions[-1].accepted
    assert not r.artifacts and not r.handoffs and r.current_owner == "analyst"
    assert [m.message_type for m in r.messages] == ["task"]


@pytest.mark.parametrize("registered", [False, True])
async def test_partial_dispatch_reconciles_registered_children(monkeypatch, registered):
    from agent_harness.subagents import SubagentManager

    original = SubagentManager.spawn

    async def interrupt(manager, task, **kwargs):
        if task == "b":
            await manager.wait_all()
            if registered:
                await original(manager, task, **kwargs)
            raise RuntimeError("private diagnostic")
        return await original(manager, task, **kwargs)

    monkeypatch.setattr(SubagentManager, "spawn", interrupt)
    runner = script("first")
    r = await runner.run(GROUP, "g")
    assert r.status == "failed" and r.error == "dispatch_failed"
    assert len(r.tasks) == len(r.task_tree.children) == 1 + registered
    assert r.tasks[0].status == "completed" and r.usage == U
    if registered:
        assert r.tasks[-1].status == "cancelled" and r.tasks[-1].task == "b"
    assert "private diagnostic" not in json.dumps(r.trace())
    assert not runner.agent.is_running and runner.last_result == r


async def test_state_failure_preserves_usage_after_cleanup(monkeypatch):
    from agent_harness.orchestration.state import SharedState

    def fail(*args, **kwargs):
        raise RuntimeError("private state")

    monkeypatch.setattr(SharedState, "commit", fail)
    runner = script("done")
    r = await runner.run(ONE, "g")
    assert r.error == "workflow_error" and r.status == "failed"
    assert r.tasks[0].status == "completed" and r.usage == U and not r.artifacts
    assert not runner.agent.is_running and "private state" not in json.dumps(r.trace())


async def test_callback_cancel_at_assignment_prevents_following_dispatch():
    runner = script()

    def observe(event):
        if event.kind == "task_assigned":
            runner.cancel()
        if event.kind == "agent_ended":
            raise RuntimeError("observer")

    r = await runner.run(GROUP, "g", on_event=observe)
    assert (
        r.status == "cancelled"
        and len(r.tasks) == 1
        and r.tasks[0].status == "cancelled"
    )
    assert (
        not r.agent_run_count and not r.task_tree.calls and not runner.agent.is_running
    )
