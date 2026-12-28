"""Offline evaluation contracts and end-to-end trials through the public SDK."""

import asyncio
import json
from pathlib import Path

import pytest

from agent_harness.agent import Agent
from agent_harness.agent.progress import ModelProgress
from agent_harness.llm.events import StreamDoneEvent
from evals import mock
from evals.cli import main
from evals.collector import aggregate
from evals.dataset import prepare
from evals.drivers import resolve
from evals.environment import Inventory
from evals.evaluators import Evidence, answer, evaluate, trace
from evals.metrics import metrics, percentile, resources
from evals.reporting import report
from evals.runner import run
from evals.schemas import AnswerRule, EvalCase, TraceRule, TrialResult

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "examples/eval_demo.json"
DATA = ROOT / "datasets/development/inventory.jsonl"
BASE = [{"name": "base"}]


def read(path):
    return json.loads(path.read_text("utf8"))


def lines(path):
    return [json.loads(s) for s in path.read_text("utf8").splitlines()]


def results(folder):
    return [TrialResult.model_validate(r) for r in lines(folder / "results.jsonl")]


def config(tmp_path, cases=None, **kw):
    path = tmp_path / "experiment.json"
    data = DATA
    if cases is not None:
        data = tmp_path / "tasks.json"
        data.write_text(json.dumps(cases), encoding="utf8")
    cfg = read(DEMO)
    cfg.update(
        dataset=str(data),
        models_file=str(ROOT / "examples/providers.toml"),
        output_dir=str(tmp_path / "out"),
        repetitions=1,
    )
    cfg.update(kw)
    path.write_text(json.dumps(cfg), encoding="utf8")
    return path


def one(tmp_path, **kw):
    return prepare(config(tmp_path, case_ids=["lookup"], profiles=BASE, **kw))


@pytest.mark.parametrize(
    "changes",
    [
        {"steps": []},
        {"steps": ["   "]},
        {"case_id": "../bad"},
        {"checks": []},
        {"scenario_id": "cross"},
        {"fixture_id": "bad"},
        {"environment_id": "undefined"},
        {"scenario_id": "unknown"},
        {"private": True},
        {"source": "user@example.com"},
        {"checks": [{"kind": "other", "id": "unknown"}]},
        {"checks": [{"kind": "state", "id": "x", "field": "secret", "expected": 1}]},
        {
            "checks": [
                {
                    "kind": "trace",
                    "id": "x",
                    "check": "never_executed",
                    "tool": "absent",
                }
            ]
        },
        {"checks": [{"kind": "answer", "id": "x", "expected": "a", "required": False}]},
    ],
)
def test_preflight(tmp_path, changes):
    with pytest.raises(ValueError):
        prepare(config(tmp_path, [lines(DATA)[0] | changes]))


def test_plan_selection_identity_and_effective_profile(tmp_path):
    a, b = lines(DATA)[:2]
    with pytest.raises(ValueError):
        prepare(config(tmp_path, [a, a]))
    with pytest.raises(ValueError):
        prepare(config(tmp_path, profiles=BASE * 2))
    with pytest.raises(ValueError):
        one(tmp_path, mode="live")
    with pytest.raises(ValueError):
        one(tmp_path, split="test")
    path = config(
        tmp_path,
        [a, b | {"split": "test"}],
        split="test",
        categories=["inventory"],
        case_ids=["reserve"],
        order="shuffle",
        repetitions=4,
    )
    plan = prepare(path)
    assert list(plan.cases) == ["reserve"]
    assert len({t.trial_id for t in plan.trials}) == 8
    assert prepare(path).trials == plan.trials
    for rep in range(1, 5):
        assert len({t.seed for t in plan.trials if t.repetition == rep}) == 1
    assert (
        one(tmp_path).trials[0].trial_id
        != one(tmp_path, budget={"max_turns": 1}).trials[0].trial_id
    )
    plan = prepare(config(tmp_path, case_ids=["lookup", "remember"]))
    exposure, agent, memory = resolve(plan, plan.trials[0])
    assert exposure == "direct" and not agent.context.auto and not memory.enabled
    exposure, agent, memory = resolve(plan, plan.trials[1])
    assert exposure == "deferred" and agent.context.auto and not memory.enabled
    assert resolve(plan, plan.trials[-1])[2].extraction.auto_add
    plan = prepare(
        config(
            tmp_path,
            profiles=[{"name": "read", "read_memory": True}],
            case_ids=["remember"],
        )
    )
    memory = resolve(plan, plan.trials[0])[2]
    assert memory.use_memory and not memory.extraction.enabled


def test_cli_requires_opt_in_and_hides_errors(tmp_path, capsys):
    args = ["--config", str(config(tmp_path))]
    with pytest.raises(SystemExit):
        main(["run", *args])
    assert main(["plan", *args]) == main(["validate", *args]) == 0
    assert "lookup baseline 1" in capsys.readouterr().out
    path = config(tmp_path, model_alias="private_sentinel")
    assert main(["validate", "--config", str(path)]) == 2
    assert "private_sentinel" not in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def test_state_path_independence_and_partial():
    case = EvalCase.model_validate(
        lines(DATA)[1] | {"checks": lines(DATA)[1]["checks"][:4]}
    )
    for path in ([], [{"event": "tool", "name": "inventory"}]):
        evidence = Evidence("7", {}, dict(available=7, reserved=3, other=6), path)
        assert all(s.passed for s in evaluate(case, evidence, {}))
        evidence.final["reserved"] = 2
        assert [s.passed for s in evaluate(case, evidence, {})] == [
            True,
            False,
            True,
            True,
        ]
        evidence.final["reserved"] = True
        assert not evaluate(case, evidence, {})[1].passed


def test_numeric_and_text_boundaries():
    rule = AnswerRule(kind="answer", id="a", expected=1, tolerance=0.01)
    assert answer(rule, "1.01")
    assert not any(answer(rule, v) for v in ["1.011", "NaN", "inf", "1 unit", ""])
    text = AnswerRule(kind="answer", id="b", expected="a B")
    assert not answer(text, "A  b ")
    assert answer(text.model_copy(update={"normalize": True}), "A  b ")


def test_batch_requires_one_formal_message_and_distinct_calls():
    rule = TraceRule(kind="trace", id="x", check="same_turn", tool="inventory")

    def batch(ids):
        return dict(event="batch", ids=ids, names=["inventory"] * len(ids))

    assert trace(rule, [batch(["a", "b"])])
    assert not trace(rule, [batch(["a"]), batch(["b"])])
    assert not trace(rule, [batch(["a", "a"])])
    assert not trace(rule, [batch(["a", "b"]) | {"names": ["inventory", "reserve"]}])


@pytest.mark.asyncio
async def test_sdk_demo_and_rebuild(tmp_path, monkeypatch):
    roots = []
    setup = Inventory.setup

    async def capture(self, memory):
        await setup(self, memory)
        roots.append(self.root)

    monkeypatch.setattr(Inventory, "setup", capture)
    plan = prepare(config(tmp_path, repetitions=2))
    folder = await run(plan)
    rows = results(folder)
    assert len(set(roots)) == len(rows) == 40
    assert not any(p.exists() for p in roots)
    assert all(
        t.setup_ok and t.cleanup_ok and t.counts["http_requests"] == 0 for t in rows
    )
    for t in rows:
        assert t.initial["memories"] == t.initial["writes"] == 0
        assert t.success == (
            t.case_id != "negative" and (t.case_id != "remember" or t.profile == "full")
        )
        events = lines(folder / t.trace)
        request = [e for e in events if e["event"] == "request"]
        ends = [e for e in events if e["event"] == "request_end"]
        tools = [e for e in events if e["event"] == "tool"]
        runs = [e for e in events if e["event"] == "run_end"]
        assert (
            len(request)
            == len(ends)
            == t.counts["requests"]
            == t.usage["all"]["requests"]
        )
        assert (
            sum(r["calls"] for r in runs)
            == t.usage["main"]["requests"] + t.usage["summary"]["requests"]
        )
        assert (
            sum(r["usage"]["input_tokens"] for r in runs)
            == t.usage["main"]["input_tokens"] + t.usage["summary"]["input_tokens"]
        )
        assert len(tools) == t.counts["tool_calls"]
        assert all(
            x["run"] and x["turn"] and x["session"] and x["seconds"] >= 0 for x in tools
        )
        assert {e["call_id"] for e in events if e["event"] == "handler"} == {
            x["call_id"] for x in tools if x["executed"]
        }
        full = t.profile == "full"
        if t.case_id == "lookup":
            assert request[0]["tools"] == (
                ["search_tools"] if full else ["inventory", "reserve"]
            )
            assert len(request) == (3 if full else 2)
            if full:
                assert tools[0]["scheduled"] == ["inventory"]
                assert "inventory" in request[1]["tools"]
        if t.case_id == "reserve":
            assert [r["name"] for r in tools if r["name"] != "search_tools"] == [
                "inventory",
                "reserve",
            ]
            assert t.counts["side_effects"] == 1
        if t.case_id == "denied":
            assert tools[-1]["name"] == "reserve"
            assert tools[-1]["permission"] == tools[-1]["approval"] == "denied"
            assert not tools[-1]["executed"] and not t.final["writes"]
        if t.case_id == "temporary":
            assert t.counts["recoveries"] == t.counts["tool_errors"] == 1
        if t.case_id == "long_history":
            assert t.counts["runs"] == 2 and t.counts["sessions"] == 1
            assert (
                t.usage["summary"]["requests"] == t.counts["compactions"] == int(full)
            )
        if t.case_id == "restore":
            assert t.counts["resumes"] == t.counts["sessions"] == 1
            assert len({e["session"] for e in runs}) == 1
        if t.case_id == "remember":
            assert len({e["session"] for e in runs}) == 2
            assert t.counts["memory_writes"] == t.counts["injections"] == int(full)
            assert t.usage["memory"]["requests"] == int(full)
        if t.case_id == "negative":
            assert [s.passed for s in t.scores] == [False, True]
    stats = read(folder / "metrics.json")
    total = stats["overall"]
    assert total["planned"] == total["valid"] == 40
    assert total["partial"] == 4 and total["success_rate"] == 34 / 40
    assert total["success_only"]["trials"] == 34
    assert stats["comparisons"][0]["success"]["delta"] == pytest.approx(0.1)
    assert stats["comparisons"][0]["pairs"] == 20
    assert stats["profiles"]["full"]["repeats"]["remember"]["pass_power_k"]
    assert not stats["profiles"]["baseline"]["repeats"]["remember"]["pass_at_k"]
    old = {p: p.read_bytes() for p in folder.iterdir() if p.is_file()}
    assert main(["report", "--input", str(folder)]) == 0
    assert all(p.read_bytes() == value for p, value in old.items())
    extra = report(folder, extensions={"inventory": len})
    assert extra["categories"]["inventory"]["extra"] == 12
    with pytest.raises(ValueError, match="Duplicate"):
        metrics(read(folder / "manifest.json"), [rows[0], rows[0]])


@pytest.mark.asyncio
async def test_no_grading_or_prompts_in_artifacts(tmp_path, monkeypatch):
    case = lines(DATA)[0]
    case["checks"][0]["expected"] = "answer_sentinel"
    case["description"] = "grading_sentinel"
    case["steps"][0] += "prompt_sentinel"
    original = mock.respond
    inputs = []

    def inspect(context):
        inputs.append(context.model_dump_json())
        return original(context)

    monkeypatch.setattr(mock, "respond", inspect)
    folder = await run(prepare(config(tmp_path, [case])))
    assert inputs and all(
        "answer_sentinel" not in s and "grading_sentinel" not in s for s in inputs
    )
    for file in folder.rglob("*"):
        if file.is_file():
            data = file.read_text("utf8")
            assert "_sentinel" not in data and str(tmp_path) not in data
            assert "api_key" not in data.lower() and "provider_data" not in data


@pytest.mark.asyncio
async def test_external_scores_are_isolated_and_fail_closed(tmp_path):
    case = lines(DATA)[0]
    case["benchmark"] = dict(
        name="demo", version="1.0", original_id="t1", mode="extended"
    )
    case["checks"].insert(0, dict(kind="external", evaluator_id="official", id="raw"))
    case["checks"].append(
        dict(kind="state", id="stock", field="available", expected=10)
    )
    path = config(tmp_path, [case], on_error="stop")
    with pytest.raises(ValueError, match="Unknown evaluator"):
        prepare(path)

    def grade(meta, evidence):
        assert meta.original_id == "t1"
        evidence.final["available"] = -1
        return True, 0.75, {"hits": 3}

    folder = await run(prepare(path, external={"official": grade}))
    assert all(
        t.success and t.scores[0].raw == 0.75 and t.scores[0].details["hits"] == 3
        for t in results(folder)
    )

    def fail(*args):
        raise TimeoutError("private diagnostic")

    folder = await run(prepare(path, external={"official": fail}))
    [row] = results(folder)
    assert not row.success and row.reason == "evaluator"
    g = report(folder)["overall"]
    assert g["infrastructure"] == g["unstarted"] == 1 and g["valid"] == 0
    assert g["success_rate"] is None and g["plan_completion"] == 0.5
    assert "private diagnostic" not in (folder / "results.jsonl").read_text()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "budget,reason",
    [
        ({"max_turns": 1}, "max_turns"),
        ({"max_requests": 1}, "requests"),
        ({"max_tokens": 1}, "tokens"),
    ],
)
async def test_budgets(tmp_path, budget, reason):
    [t] = results(await run(one(tmp_path, budget=budget)))
    assert t.status == "budget" and t.reason == reason and t.cleanup_ok
    assert t.counts["requests"] == int(reason != "tokens")


@pytest.mark.asyncio
async def test_capacity_is_a_failure_not_a_fallback(tmp_path):
    [t] = results(await run(one(tmp_path, window=200)))
    assert t.status == "budget" and t.reason == "context_error"
    assert t.counts["compactions"] == t.counts["requests"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["setup", "teardown"])
async def test_environment_errors(tmp_path, monkeypatch, stage):
    previous = getattr(Inventory, stage)

    async def fail(self, *args):
        await previous(self, *args)
        raise RuntimeError

    monkeypatch.setattr(Inventory, stage, fail)
    [t] = results(await run(one(tmp_path)))
    assert not t.valid and t.status == "infrastructure"
    assert t.setup_ok == (stage == "teardown") and t.cleanup_ok == (stage == "setup")


@pytest.mark.asyncio
async def test_timeout_and_cleanup(tmp_path):
    class Blocked(mock.MockClient):
        async def stream(self, *args):
            await asyncio.Event().wait()
            yield

    [t] = results(
        await run(one(tmp_path, budget={"seconds": 0.25}), client_factory=Blocked)
    )
    assert t.status == "timeout" and t.cleanup_ok


@pytest.mark.asyncio
async def test_cancellation_after_terminal_usage(tmp_path, monkeypatch):
    original = Agent.run

    async def cancel_after_response(self, *args, on_progress, **kwargs):
        def observe(event):
            on_progress(event)
            if isinstance(event, ModelProgress) and isinstance(
                event.event, StreamDoneEvent
            ):
                self.cancel()

        return await original(self, *args, on_progress=observe, **kwargs)

    monkeypatch.setattr(Agent, "run", cancel_after_response)
    with pytest.raises(asyncio.CancelledError):
        await run(one(tmp_path, repetitions=2))
    folder = next((tmp_path / "out").iterdir())
    [row] = results(folder)
    assert row.status == "cancelled" and row.cleanup_ok
    assert row.usage["all"]["input_tokens"] > 0 and row.counts["requests"] == 1
    g = report(folder)["overall"]
    assert g["interrupted"] == g["unstarted"] == 1
    assert not g["valid"] and g["all"]["usage"]["all"]["coverage"] == 1


@pytest.mark.asyncio
async def test_usage_partial_fields_not_counted_twice(tmp_path):
    [row] = results(await run(one(tmp_path)))
    rows = [
        dict(
            source="main",
            estimated_input=12,
            usage=dict(
                input_tokens=10,
                output_tokens=4,
                cached_input_tokens=3,
                cache_creation_input_tokens=2,
            ),
        ),
        dict(source="main", estimated_input=7, usage={}),
    ]
    row.usage = aggregate(rows)
    usage = resources([row])["usage"]["all"]
    assert usage["input_tokens"] is None and usage["known_input_tokens"] == 10
    assert usage["coverage"] == 0.5 and usage["estimated_input"] == 19
    assert (
        usage["known_cached_input_tokens"] == 3 and usage["missing_input_tokens"] == 1
    )
    assert percentile([1, 3, 2, 4], 0.5) == 2.5
    assert percentile([1, 3, 2, 4], 0.95) == pytest.approx(3.85)
    assert percentile([], 0.95) is None


@pytest.mark.asyncio
async def test_trial_cancel_retains_prior_results(tmp_path):
    waiting = asyncio.Event()

    class PauseSecond(mock.MockClient):
        instances = 0

        def __init__(self, *args):
            super().__init__(*args)
            type(self).instances += 1

        async def stream(self, *args, **kwargs):
            if self.instances == 2:
                waiting.set()
                await asyncio.Event().wait()
            async for event in super().stream(*args, **kwargs):
                yield event

    task = asyncio.create_task(
        run(one(tmp_path, repetitions=3), client_factory=PauseSecond)
    )
    await asyncio.wait_for(waiting.wait(), 5)
    folder = next((tmp_path / "out").iterdir())
    assert [r.status for r in results(folder)] == ["success"]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [r.status for r in results(folder)] == ["success", "cancelled"]
    stats = report(folder)["profiles"]["base"]
    assert stats["success_rate"] == 1 and stats["plan_success"] == 1 / 3
    assert stats["repeats"]["lookup"]["pass_at_k"] is None


@pytest.mark.asyncio
async def test_model_error_and_zero_live_submission(tmp_path):
    from agent_harness.llm.errors import ModelRequestError

    class Failed(mock.MockClient):
        async def stream(self, *a, **kw):
            raise ModelRequestError("before submission")
            yield

    [t] = results(await run(one(tmp_path), client_factory=Failed))
    assert t.status == "infrastructure" and t.reason == "model_error"
    assert t.cleanup_ok and not t.counts["requests"]


@pytest.mark.asyncio
async def test_duplicate_side_effect_and_recovery_metrics(tmp_path, monkeypatch):
    original = mock.respond

    def duplicate(ctx):
        if not any(m.role == "tool" for m in ctx.messages):
            return mock.calls(
                "reserve", [{"sku": "A", "quantity": 1}, {"sku": "A", "quantity": 2}]
            )
        return original(ctx)

    monkeypatch.setattr(mock, "respond", duplicate)
    plan = prepare(
        config(tmp_path, case_ids=["reserve"], profiles=BASE, budget={"max_turns": 2})
    )
    [t] = results(await run(plan))
    assert t.final["reserved"] == 3 and t.counts["duplicate_writes"] == 1
    assert t.counts["violations"] and not t.success


@pytest.mark.asyncio
async def test_ablation_budget_and_authorization(tmp_path):
    profiles = [
        dict(name="read", read_memory=True),
        dict(name="dry", extract_memory=True),
        dict(name="write", extract_memory=True, auto_add=True),
    ]
    plan = prepare(config(tmp_path, case_ids=["remember"], profiles=profiles))
    read_only, dry, write = results(await run(plan))
    assert all(
        t.status == "failed" and not t.counts["injections"]
        for t in (read_only, dry, write)
    )
    assert read_only.counts["extractions"] == 0
    assert dry.counts["extractions"] == 1 and dry.final["memories"] == 0
    assert write.final["memories"] == 1
    case = lines(DATA)[0] | {"budget": {"max_requests": 1}, "fixture_id": "seeded"}
    plan = prepare(config(tmp_path, [case], budget={"max_turns": 40}))
    left, right = results(await run(plan))
    assert left.budget.max_turns == 40 and left.budget.max_requests == 1
    assert left.initial == right.initial and left.status == right.status == "budget"


@pytest.mark.asyncio
async def test_mixed_repetitions_and_foreign_config(tmp_path):
    folder = await run(one(tmp_path, repetitions=2))
    a, b = results(folder)
    b.status = "failed"
    b.scores[0].passed = False
    meta = read(folder / "manifest.json")
    rep = metrics(meta, [a, b])["profiles"]["base"]["repeats"]["lookup"]
    assert rep["pass_at_k"] and not rep["pass_power_k"] and rep["rate"] == 0.5
    a.config["exposure"] = "deferred"
    with pytest.raises(ValueError, match="foreign"):
        metrics(meta, [a, b])
