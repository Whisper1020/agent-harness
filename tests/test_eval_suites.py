"""Frozen suite contracts. BFCL source is optional for SDK-only installations."""

import json
from copy import deepcopy

import pytest

from evals import bfcl
from evals.audit import capacity, reference_replay
from evals.catalog import registry, state_hash
from evals.dataset import prepare
from evals.evaluators import Evidence, evaluate
from evals.freeze import candidates
from evals.public import grade, prehistory
from evals.reporting import report
from evals.runner import run
from evals.schemas import TrialResult

ROOT = bfcl.ROOT
PUBLIC = pytest.mark.skipif(
    not bfcl.checkout().exists(), reason="Optional pinned BFCL source"
)
LOCK = json.loads((ROOT / "datasets/manifest.json").read_text("utf8"))


def plan_for(index):
    return prepare(next((ROOT / "examples/evaluation").glob(f"e{index}_*.json")))


def rows(folder):
    return [
        TrialResult.model_validate_json(s)
        for s in (folder / "results.jsonl").read_text("utf8").splitlines()
    ]


def events(folder, t):
    return [json.loads(s) for s in (folder / t.trace).read_text("utf8").splitlines()]


async def execute(index, tmp_path, first=False):
    plan = plan_for(index)
    plan.config.output_dir = str(tmp_path)
    if first:
        plan.trials = plan.trials[: len(plan.config.profiles)]
    folder = await run(plan)
    results = rows(folder)
    assert all(
        t.valid and t.setup_ok and t.cleanup_ok and not t.counts["http_requests"]
        for t in results
    )
    return plan, folder, results


def test_frozen_manifest_and_derivation():
    seen = set()
    for i, counts in enumerate([(10, 30), (5, 15), (4, 11), (5, 10), (5, 15)], 1):
        s = LOCK["suites"][f"e{i}"]
        assert s["split"] == dict(dev=counts[0], test=counts[1])
        assert not seen.intersection(s["ids"])
        seen.update(s["ids"])
    assert len(seen) == 110
    for name, sha in LOCK["files"].items():
        assert bfcl.digest((ROOT / name).read_bytes().replace(b"\r\n", b"\n")) == sha
    assert len({task.rsplit("_", 1)[1] for task in LOCK["families"]}) == 40
    for task, item in LOCK["families"].items():
        assert LOCK["suites"]["e1"]["ids"]["e1_" + task] == item["split"]
        for child in item["children"]:
            assert child.endswith("_" + task)
            assert LOCK["suites"][child[:2]]["ids"][child] == item["split"]
    assert sum(len(f["children"]) for f in LOCK["families"].values()) == 35


def test_frozen_rejects_profile_change(tmp_path):
    p = ROOT / "examples/evaluation/e4_memory.json"
    data = json.loads(p.read_text())
    data["profiles"][0]["read_memory"] = True
    data["models_file"] = str((p.parent / data["models_file"]).resolve())
    q = tmp_path / "bad.json"
    q.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="profile"):
        prepare(q)


def test_optional_checkout_absent(tmp_path, monkeypatch):
    monkeypatch.setenv("BFCL_ROOT", str(tmp_path))
    with pytest.raises(FileNotFoundError):
        bfcl.verify()
    assert len(plan_for(4).trials) == 45
    assert len(plan_for(5).trials) == 20


@PUBLIC
@pytest.mark.asyncio
async def test_import_and_replay_all_references(tmp_path):
    selected, audit = candidates()
    assert selected == json.loads((bfcl.PUBLIC / "splits.json").read_text())
    assert len(audit) == 600
    assert len(plan_for(1).trials) == 40
    for item in selected:
        task = item["task"]
        assert await reference_replay(task, tmp_path) == len(bfcl.steps(task))
        assert bfcl.fingerprint(bfcl.entry(task)) == item["initial"]
        assert bfcl.fingerprint(bfcl.reference(task)) == item["reference"]
        assert all(
            bfcl.official(task, bfcl.reference_batches(task))[k] == v
            for k, v in {"valid": True}.items()
        )


@PUBLIC
def test_official_errors_and_order_equivalence():
    task = "multi_turn_base_83"
    correct = bfcl.reference_batches(task)

    def verdict(batches):
        direct = bfcl.check_decoded(
            task,
            [
                [[bfcl.render(n, a, {n}) for n, a in batch] for batch in turn]
                for turn in batches
            ],
        )
        actual = bfcl.official(task, batches)
        assert (actual["valid"], actual.get("error_type")) == (
            direct["valid"],
            direct.get("error_type"),
        )
        return actual.get("error_type")

    swapped = deepcopy(correct)
    swapped[0][0].reverse()
    assert verdict(swapped) is None
    bad = deepcopy(correct)
    bad[0][0][0][1]["liter"] = 999
    assert verdict(bad) == "multi_turn:execution_response_mismatch"
    missing = deepcopy(correct)
    missing[0][0].pop(0)
    assert verdict(missing) == "multi_turn:execution_response_mismatch"
    wrong_state = deepcopy(correct)
    wrong_state[0][0].pop()
    assert verdict(wrong_state) == "multi_turn:instance_state_mismatch"
    late = deepcopy(correct)
    late[2] = late[1] + late[2]
    late[1] = []
    assert verdict(late) == "multi_turn:empty_turn_model_response"
    assert (
        bfcl.official(task, correct[:-1])["error_type"] == "multi_turn:force_terminated"
    )
    assert bfcl.official(task, correct, terminated=True)["valid"] is False
    assert verdict(correct) is None


@PUBLIC
def test_no_dynamic_methods_or_expressions():
    with pytest.raises(ValueError):
        bfcl.render("unknown", {}, {"get_status"})
    with pytest.raises(ValueError):
        bfcl.render("get_status", {"bad key": 1}, {"get_status"})
    with pytest.raises(ValueError):
        bfcl.check_decoded("multi_turn_base_83", [[["liter_to_gallon(liter=other())"]]])


@PUBLIC
@pytest.mark.asyncio
async def test_catalog_boundaries(tmp_path):
    from agent_harness.core.messages import ToolCallBlock
    from agent_harness.tools import ToolContext, ToolExecutor

    plan = plan_for(2)
    assert len(plan.trials) == 40
    task = "multi_turn_base_83"
    objects = bfcl.instances(task)
    before = state_hash(objects)
    model = plan.models.select_model(plan.config.model_alias)
    for size in (20, 100, 500):
        measured = await capacity(
            task, size, model, plan.models.providers[model.provider], tmp_path
        )
        assert measured == LOCK["catalogs"][task][str(size)]
        assert measured["applicable"] == (size >= 22)
    reg = registry(task, objects, 100)
    name = next(n for n in reg.list_names() if n.endswith("_audit"))
    result = await ToolExecutor().execute(
        ToolCallBlock(id="probe", name=name, arguments={"record_id": "ref"}),
        reg.select(reg.list_names()),
        ToolContext(tmp_path),
    )
    assert not result.is_error and state_hash(objects) == before


@PUBLIC
def test_search_and_distractors_do_not_mask_strict_failure():
    case = next(iter(plan_for(2).cases.values()))
    task = case.benchmark.original_id
    from evals.catalog import execute_business

    objects = bfcl.instances(task)
    funcs = bfcl.methods(task, objects)
    evidence = []
    for turn in bfcl.reference_batches(task):
        evidence.append(dict(event="run_start"))
        for batch in turn:
            evidence.append(dict(event="batch"))
            evidence.extend(
                dict(
                    event="tool",
                    name=n,
                    args=a,
                    status="success",
                    executed=True,
                    permission="allowed",
                    output=execute_business(funcs[n], deepcopy(a)),
                )
                for n, a in batch
            )
        evidence.append(dict(event="run_end", stop="completed"))
        evidence.append(dict(event="user_turn_end", state=state_hash(objects)))
    evidence.insert(
        2, dict(event="tool", name="search_tools", status="success", executed=True)
    )
    ev = Evidence("", {}, {"state": state_hash(objects)}, evidence)
    assert grade(case.benchmark, ev)[:2] == (True, 1)
    tampered = deepcopy(ev)
    tampered.rows[3]["output"] = "fabricated"
    assert grade(case.benchmark, tampered)[:2] == (False, 1)
    tampered = deepcopy(ev)
    tampered.rows[3]["executed"] = False
    assert grade(case.benchmark, tampered)[:2] == (False, 1)
    tampered = deepcopy(ev)
    tampered.rows[-1]["state"] = "stale"
    assert grade(case.benchmark, tampered)[:2] == (False, 1)
    evidence.insert(
        3, dict(event="tool", name="warehouse_get_status", status="success")
    )
    passed, raw, detail = grade(case.benchmark, ev)
    assert not passed and raw == 1 and detail["foreign_calls"] == 1
    evidence[4]["status"] = "error"
    assert grade(case.benchmark, ev)[2]["business_errors"] == 1


@PUBLIC
@pytest.mark.asyncio
@pytest.mark.parametrize("index", [1, 2, 3])
async def test_sdk_public_multi_turn_and_isolation(index, tmp_path, monkeypatch):
    from evals.mock import MockClient

    inputs = []
    probe = MockClient.probe

    def observe(self, ctx):
        inputs.append(ctx.model_dump_json())
        return probe(self, ctx)

    monkeypatch.setattr(MockClient, "probe", observe)
    plan, folder, results = await execute(index, tmp_path, True)
    assert inputs and all(
        "ground_truth" not in s
        and "possible_answer" not in s
        and "evaluator_id" not in s
        for s in inputs
    )
    for t in results:
        e = events(folder, t)
        assert (
            len([r for r in e if r["event"] == "user_turn_end"])
            == len(plan.cases[t.case_id].steps)
            == t.counts["runs"]
        )
        assert t.counts["sessions"] == 1 and t.scores[0].raw == 0 and not t.success
        assert (
            t.counts["requests"]
            == t.usage["main"]["requests"] + t.usage["summary"]["requests"]
        )
        if index == 2:
            assert t.initial["catalog"] == 100
            assert t.scores[0].details["initial_tools"] == (
                1 if t.profile == "deferred" else 100
            )
            assert (t.scores[0].details["searches"] > 0) == (t.profile == "deferred")
        if index == 3:
            assert (t.counts["compactions"] > 0) == (t.profile == "compression")
            assert e[0]["digest"] == LOCK["history"]
            assert t.config["model"]["context_window"] == 500000
            assert (
                t.usage["all"]["input_tokens"]
                == t.usage["main"]["input_tokens"] + t.usage["summary"]["input_tokens"]
            )
    old = (folder / "metrics.json").read_bytes()
    assert report(folder)["overall"]["failed"] == len(results)
    assert old == (folder / "metrics.json").read_bytes()


def test_preset_history_pairing():
    from agent_harness.llm.history import validate_tool_history

    history = list(prehistory())
    validate_tool_history(history)
    assert len(history) == 288
    assert len({m.id for m in history}) == len(history)
    assert all(m.tool_name == "archive_inspection" for m in history if m.role == "tool")


@pytest.mark.asyncio
async def test_memory_full_vs_reference_and_off(tmp_path):
    plan, folder, results = await execute(4, tmp_path)
    assert len(results) == 45
    for t in results:
        case = plan.cases[t.case_id]
        positive = case.fixture_id != "refused"
        assert t.success == (t.profile != "off" or not positive)
        assert t.initial["memories"] == int(t.profile == "retrieval" and positive)
        assert t.final["auto"] == int(t.profile == "full" and positive)
        assert t.counts["sessions"] == 2
        if t.profile != "full":
            assert t.usage["memory"]["requests"] == 0
        elif positive:
            assert t.usage["memory"]["requests"] >= 1
        if case.fixture_id in ("other", "deleted", "refused"):
            logs = events(folder, t)
            target = [r["session"] for r in logs if r["event"] == "session"][-1]
            assert not any(
                r["injected"]
                for r in logs
                if r["event"] == "request" and r["session"] == target
            )
        if case.fixture_id == "workflow" and t.success:
            assert t.final["checked"] and t.final["operations"] == 1
    stats = report(folder)
    assert stats["profiles"]["full"]["diagnostics"]["memory"]["precision"] == 1
    assert stats["profiles"]["retrieval"]["diagnostics"]["memory"]["recall"] is None
    assert [p["pairs"] for p in stats["comparisons"]] == [0, 15, 0]


@pytest.mark.asyncio
async def test_fault_outcomes_and_negative_controls(tmp_path):
    plan, folder, results = await execute(5, tmp_path)
    assert len(results) == 20
    for t in results:
        assert t.success
        case = plan.cases[t.case_id]
        corrupted = t.final | {"writes": 98}
        evidence = Evidence("隔离检查", t.initial, corrupted, events(folder, t))
        assert not all(s.passed for s in evaluate(case, evidence, {}))
        if case.category == "cancel":
            assert t.final["known"] == t.usage["main"]["complete"]
            assert t.final["cancelled"] == (case.fixture_id != "commit")
        if case.category == "resume":
            assert t.final["recovered"] and t.final["guarded"] == bool(
                t.final["uncertain"]
            )
        if case.fixture_id == "snapshot":
            assert t.counts["executions"] == 1 and not t.final["writes"]
    stats = report(folder)["overall"]
    assert stats["interrupted"] == 0 and stats["successful"] == 20
    assert stats["all"]["usage"]["all"]["coverage"] < 1


def test_projection_denominators_and_missing_scores():
    from types import SimpleNamespace

    from evals.metrics import diagnostics
    from evals.schemas import Score

    def sample(status, raw=None):
        return SimpleNamespace(
            status=status,
            valid=status not in ("cancelled", "infrastructure"),
            success=status == "success",
            counts={"bfcl_trial": 1, "compactions": 0},
            scores=[]
            if raw is None
            else [
                Score(id="business", required=True, passed=status == "success", raw=raw)
            ],
        )

    group = [
        sample("success", 1),
        sample("failed", 1),
        sample("timeout"),
        sample("budget"),
        sample("cancelled"),
        sample("infrastructure"),
    ]
    d = diagnostics(group)["bfcl"]
    assert (d["valid"], d["scored"], d["missing"]) == (4, 2, 2)
    assert (d["rate"], d["coverage"], d["benchmark_end_to_end"], d["strict_rate"]) == (
        1,
        0.5,
        0.5,
        0.25,
    )
    assert diagnostics(group[2:])["bfcl"]["rate"] is None
    assert diagnostics(group[2:])["bfcl"]["coverage"] == 0
    assert diagnostics(group[4:])["bfcl"]["benchmark_end_to_end"] is None
    assert diagnostics([sample("budget", 1)])["bfcl"]["benchmark_end_to_end"] == 0


def test_execution_error_taxonomy_and_recovery(monkeypatch):
    from evals.catalog import execute_business
    from evals.evidence import error_kind, verify_business

    monkeypatch.setattr(bfcl, "instances", lambda _: {})

    def lookup(value):
        return {"error": "missing"} if not value else {"value": value}

    monkeypatch.setattr(bfcl, "methods", lambda *_: {"lookup": lookup})

    def attempt(value):
        return dict(
            event="tool",
            name="lookup",
            args=dict(value=value),
            status="success",
            executed=True,
            permission="allowed",
            output=execute_business(lookup, dict(value=value)),
        )

    bad, good = attempt(0), attempt(1)
    assert error_kind(bad) == "business_error_count"
    assert not error_kind(good | dict(output='{"error":""}'))
    assert (
        error_kind(good | dict(output="Error during execution: bad"))
        == "execution_errors"
    )
    assert (
        error_kind(
            good | dict(permission="denied", executed=False, error="permission_denied")
        )
        == "permission_denied"
    )
    final = {"state": state_hash({})}
    batch = {"event": "batch"}

    def grade_path(*events):
        return verify_business(
            "fixture",
            [
                {"event": "run_start"},
                batch,
                *events,
                dict(event="user_turn_end", **final),
            ],
            final,
        )

    assert grade_path(bad, good)["unrecovered_errors"] == 1
    assert grade_path(bad, batch, good)["recovered_errors"] == 1
    assert grade_path(bad, batch, bad)["unrecovered_errors"] == 2
    assert (
        grade_path(
            bad,
            dict(event="user_turn_end", **final),
            dict(event="run_start"),
            batch,
            good,
        )["recovered_errors"]
        == 0
    )
    invalid = bad | dict(error="invalid_arguments", executed=False)
    assert grade_path(invalid, batch, good)["invalid_arguments"] == 1
    assert grade_path(invalid, batch, good)["recovered_errors"] == 1
    assert (
        grade_path(bad | dict(executed=False), batch, good)["unrecovered_errors"] == 1
    )

    def methods(_, state):
        def mutate(value):
            state["changed"] = True
            return lookup(value)

        return {"lookup": mutate}

    monkeypatch.setattr(bfcl, "methods", methods)
    assert grade_path(bad, batch, good)["recovered_errors"] == 0


def test_discovery_requires_same_run_and_next_request():
    from evals.evidence import discovery_runs

    def req(turn, *names):
        return dict(event="request", source="main", turn=turn, tools=list(names))

    def search(turn, *names):
        return dict(
            event="tool",
            turn=turn,
            name="search_tools",
            scheduled=list(names),
            matched=len(names),
        )

    start = {"event": "run_start"}
    rows = [
        start,
        req(1),
        search(1, "b"),
        req(2, "b"),
        start,
        req(1),
        search(1, "a"),
        req(2, "a"),
    ]
    reference = [[[("a", {})]], [[("b", {})]]]
    runs = list(discovery_runs(rows, reference))
    assert sum(r["run_hits"] for r in runs) == 0
    assert sum(r["activated_unused"] for r in runs) == 2
    rows = [
        start,
        req(1),
        search(1),
        req(2),
        search(2, "a"),
        req(3, "a"),
        dict(event="tool", turn=3, name="a", executed=True),
        search(3, "b"),
        start,
        req(1, "b"),
    ]
    first, second = discovery_runs(rows, reference)
    assert first["first_hit_request"] == 3 and first["retry_hits"] == 1
    assert first["empty_searches"] == first["activated_used"] == first["run_hits"] == 1
    assert first["run_activated"] == 1 and not second["run_hits"]
    late = [start, req(1), search(1, "a"), req(2), req(3, "a")]
    assert next(discovery_runs(late, reference))["run_hits"] == 0


@PUBLIC
@pytest.mark.asyncio
async def test_shuffled_catalog_matches_both_arms_and_frozen_order(tmp_path):
    plan, folder, items = await execute(2, tmp_path, True)
    direct, deferred = items
    assert direct.initial == deferred.initial
    task = plan.cases[direct.case_id].benchmark.original_id
    info = LOCK["catalogs"][task]["100"]
    names = events(folder, direct)[0]["names"]
    assert events(folder, deferred)[0]["names"] == names
    assert (
        next(e["tools"] for e in events(folder, direct) if e["event"] == "request")
        == names
    )
    assert (
        bfcl.fingerprint(names)
        == info["order_sha256"]
        == direct.initial["order_sha256"]
    )
    assert all(names[v - 1] == k for k, v in info["reference_positions"].items())
    alt = registry(task, bfcl.instances(task), 100, seed=direct.seed + 1).list_names()
    assert set(alt) == set(names) and alt != names
    assert any(n.endswith(("_history", "_preview", "_template")) for n in names)
    diag = report(folder)["overall"]["diagnostics"]
    assert diag["discovery"]["run_targets"] == deferred.scores[0].details["run_targets"]
    assert diag["bfcl"]["recall"] == diag["discovery"]["trial_union_recall"]
    assert len(
        [r for r in events(folder, deferred) if r["event"] == "discovery_run"]
    ) == len(bfcl.steps(task))
    for key in (
        "agent",
        "scenario",
        "setup",
        "grading",
        "cleanup",
        "trace_write",
        "model_main",
    ):
        assert direct.duration >= direct.timings[key] >= 0
    assert report(folder)["comparisons"][0]["agent_seconds"]["n"] == 1


@PUBLIC
@pytest.mark.asyncio
async def test_natural_history_is_not_seeded(tmp_path):
    natural, folder, items = await execute("3a", tmp_path, True)
    seeded = plan_for(3)
    for case in natural.cases.values():
        other = seeded.cases[case.case_id.replace("e3a_", "e3_")]
        assert case.steps == other.steps and case.split == other.split
    assert all(
        not any(r["event"] == "preset" for r in events(folder, t)) for t in items
    )
    assert all(t.config["context"]["safety_margin"] != 460000 for t in items)


@pytest.mark.asyncio
async def test_midtask_requires_preserved_evidence_and_correct_run(
    tmp_path, monkeypatch
):
    from evals import mock
    from evals.controlled import ordered_steps

    _, folder, items = await execute("3c", tmp_path)
    assert len(items) == 8 and all(t.success for t in items)
    for t in items:
        trace = events(folder, t)
        # The frozen evaluator assigns main_before only to committed summaries.
        # A planning skip must be local and must never count as the required cut.
        decisions = [r for r in trace if r["event"] == "compression_end"]
        compress = [r for r in decisions if r["after"] is not None]
        assert all(r["calls"] == 0 for r in decisions if r["after"] is None)
        assert bool(compress) == (t.profile == "compression")
        assert all(r["main_before"] > 0 and r["calls"] == 1 for r in compress)
        assert t.counts["repeat_effects"] == 0
        if compress:
            assert t.counts["constraint_retained"] == t.counts["fact_retained"] == 1
            assert t.timings["compression"] > 0
        tools = [r for r in trace if r["event"] == "tool"]
        tools[-1]["run"] = tools[1]["run"]
        assert not ordered_steps(trace, "ledger_steps")
    monkeypatch.setattr(mock, "summary_text", lambda ctx: "历史已压缩")
    _, folder, items = await execute("3c", tmp_path, True)
    assert items[0].success and not items[1].success
    assert (
        items[1].counts["fact_retained"] == items[1].counts["constraint_retained"] == 0
    )
    assert (
        report(folder)["profiles"]["compression"]["diagnostics"]["context"][
            "post_success"
        ]
        == 0
    )


def test_memory_format_contract():
    negative = 0
    for case in plan_for(4).cases.values():
        assert "只回答编号" in case.steps[-1] and "UNKNOWN" in case.steps[-1]
        expected = next(s.expected for s in case.checks if s.id == "answer")
        assert expected != "未知"
        negative += int(expected == "UNKNOWN")
    assert negative == 4


@pytest.mark.asyncio
async def test_procedure_requires_session_b_serial_checks(tmp_path):
    from evals.controlled import ordered_steps

    plan, folder, items = await execute("4a", tmp_path)
    assert len(items) == 15
    for t in items:
        case = plan.cases[t.case_id]
        assert "核验" not in case.steps[-1]
        if t.profile == "off":
            assert not t.success and t.final["operations"] == 0
        if case.fixture_id == "blocked":
            assert t.final["writes"] == 0
        if t.profile == "full":
            assert t.final["auto"] == 1 and t.timings["memory_wait"] >= 0
        if t.profile != "off" and case.category == "procedure":
            assert t.success
            trace = events(folder, t)
            calls = [r for r in trace if r["event"] == "tool"]
            if len(calls) > 1:
                calls[-1]["turn"] = calls[0]["turn"]
                assert not ordered_steps(trace, "release_steps")
            calls[0]["session"] = "earlier"
            assert not ordered_steps(trace, "release_steps")
    assert [p["pairs"] for p in report(folder)["comparisons"]] == [0, 5, 0]
