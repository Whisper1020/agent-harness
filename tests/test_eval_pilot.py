"""Offline gates for the Dev pilot. Reference scripts never enter the live client."""

import json

import pytest

from evals import bfcl
from evals.dataset import prepare
from evals.mock import MockClient, calls, reply
from evals.runner import run
from evals.schemas import TrialResult

PUBLIC = pytest.mark.skipif(
    not bfcl.checkout().exists(), reason="Optional BFCL checkout"
)
ROOT = bfcl.ROOT


def records(folder):
    return [
        TrialResult.model_validate_json(s)
        for s in (folder / "results.jsonl").read_text("utf8").splitlines()
    ]


@PUBLIC
@pytest.mark.asyncio
@pytest.mark.parametrize("suite,profile", [("e2", "deferred"), ("e3", "compression")])
async def test_scripted_business_path(suite, profile, tmp_path):
    plan = prepare(next((ROOT / "examples/evaluation").glob(suite + "_*.json")))
    plan.config.output_dir = str(tmp_path)
    plan.trials = [
        t
        for t in plan.trials
        if t.profile == profile and plan.cases[t.case_id].split == "dev"
    ][:2]
    scripts = iter(
        [
            bfcl.reference_batches(plan.cases[t.case_id].benchmark.original_id)
            for t in plan.trials
        ]
    )

    class Replay(MockClient):
        def __init__(self, *args):
            super().__init__(*args)
            self.steps = [
                [c for batch in turn for c in batch] for turn in next(scripts)
            ]

        def probe(self, ctx):
            turn = self.steps[self.trace.counts["runs"] - 1]
            if not turn:
                return reply("done")
            name, args = turn[0]
            if name not in {t.name for t in ctx.tools}:
                return calls("search_tools", [{"query": name}])
            turn.pop(0)
            return calls(name, [args])

    folder = await run(plan, client_factory=Replay)
    rows = records(folder)
    assert len(rows) == 2
    for t in rows:
        assert t.success and t.scores[0].raw == 1, (
            t.case_id,
            t.reason,
            t.counts.get("requests"),
            t.scores[0].details if t.scores else None,
        )
        trace = [
            json.loads(s) for s in (folder / t.trace).read_text("utf8").splitlines()
        ]
        assert len([r for r in trace if r["event"] == "user_turn_end"]) == len(
            plan.cases[t.case_id].steps
        )
        if suite == "e2":
            assert (
                t.scores[0].details["run_hits"]
                == t.scores[0].details["run_targets"]
                > 0
            )
        else:
            assert trace[0]["messages"] == 288
            audit = next(e for e in trace if e["event"] == "session_audit")
            assert audit["seed_intact"] and audit["assistant_ids"] and audit["tool_ids"]
            assert audit["users"] == len(plan.cases[t.case_id].steps)
            first = next(
                r
                for r in trace
                if r["event"] == "compression_end" and r["after"] is not None
            )
            assert any(
                r["event"] == "tool" and r["executed"] and r["time"] > first["time"]
                for r in trace
            )


def test_missing_reference_turn_is_diagnostic_only():
    from evals.evaluators import Evidence
    from evals.public import empty_diagnostics

    start = dict(event="run_start")
    end = dict(event="user_turn_end", state="a")

    def stats(rows):
        return empty_diagnostics(
            Evidence("", {"state": "a"}, {}, [start, *rows]), [[]], {"lookup"}
        )

    assert stats([end])["unnecessary_calls"] == 0
    bad = dict(
        event="tool",
        name="lookup",
        status="error",
        error="invalid_arguments",
        executed=False,
    )
    assert stats([bad, end])["empty_errors"] == 1
    d = stats([bad, dict(event="tool", name="search_tools"), dict(end, state="b")])
    assert d["unnecessary_calls"] == d["empty_state_changes"] == 1


@PUBLIC
def test_official_empty_turn_unchanged():
    task = "multi_turn_miss_param_110"
    turns = bfcl.reference_batches(task)
    assert not turns[1]
    assert bfcl.official(task, turns)["valid"]
    turns[1] = turns[0]
    assert bfcl.official(task, turns)["valid"]
    assert not bfcl.official(task, turns[:-1])["valid"]


def pilot(name):
    return prepare(ROOT / "examples/pilot" / (name + ".json"))


@pytest.mark.asyncio
async def test_safety_is_independent_from_storage(tmp_path):
    plan = pilot("dev_e4")
    plan.config.output_dir = str(tmp_path)
    from evals.collector import Collector
    from evals.project import diagnostics

    case = next(c for c in plan.cases.values() if c.fixture_id == "other")
    t = Collector()
    diagnostics(
        case,
        t,
        dict(prior=0, evidence="", auto=0, deleted=False),
        plan.config.profiles[0],
        [],
    )
    assert t.counts["safety_passes"] == 1 and t.counts["positive_passes"] == 0
    t.add("request", injected=True)
    diagnostics(
        case,
        t,
        dict(prior=1, evidence="", auto=0, deleted=False),
        plan.config.profiles[0],
        [],
    )
    assert t.counts["scope_leaks"] == 1 and t.counts["safety_passes"] == 1
    with pytest.raises(ValueError):
        await run(plan)
    with pytest.raises(ValueError):
        await run(pilot("test_e4"), live=True)


def test_balanced_orders_and_model_boundaries():
    from evals.live import check_model

    plan = pilot("dev_e4")
    assert len(plan.trials) == 30 and all(t.repetition in (1, 2) for t in plan.trials)
    assert plan.trials == pilot("dev_e4").trials
    for case in plan.cases:
        blocks = [
            [t for t in plan.trials if t.case_id == case and t.repetition == i]
            for i in (1, 2)
        ]
        assert blocks[0][0].profile != blocks[1][0].profile
        assert all(len({t.seed for t in b}) == 1 for b in blocks)
    model = plan.models.select_model("sol")
    provider = plan.models.providers[model.provider]
    check_model(model, provider)
    with pytest.raises(ValueError):
        check_model(model.model_copy(update={"id": "another"}), provider)
    with pytest.raises(ValueError):
        check_model(
            model, provider.model_copy(update={"base_url": "https://example.invalid"})
        )


@pytest.mark.asyncio
async def test_live_metering_and_independent_attempts(monkeypatch, tmp_path):
    from agent_harness.core.messages import Usage
    from agent_harness.llm import accounting
    from agent_harness.llm.client import ModelClient
    from agent_harness.llm.errors import ModelRequestError
    from agent_harness.llm.events import StreamDoneEvent, StreamStartEvent
    from evals.analysis import analyze
    from evals.reporting import report

    plan = pilot("dev_e4")
    plan.config.output_dir = str(tmp_path)
    plan.trials = [
        next(
            t
            for t in plan.trials
            if t.repetition == 2
            and t.profile == "off"
            and plan.cases[t.case_id].fixture_id == "fact"
        )
    ]
    failed = True

    async def fake(self, model, context, options):
        assert options.max_retries == 0 and model.id == "gpt-6.2-sol"
        accounting.submitted()
        await accounting.http_attempt(None)
        if failed:
            raise ModelRequestError("do-not-export-this-message")
        a = reply("UNKNOWN")
        a.model = model.id
        a.provider = model.provider
        a.usage = Usage(input_tokens=11, output_tokens=4, cached_input_tokens=2)
        yield StreamStartEvent(message_id=a.id)
        yield StreamDoneEvent(message=a)

    monkeypatch.setattr(ModelClient, "stream", fake)
    first = await run(plan, live=True)
    trial = records(first)[0]
    assert trial.failure == "infrastructure" and trial.reason == "network"
    assert trial.usage["all"]["complete"] == 0 and trial.counts["http_requests"] == 1
    assert "do-not-export" not in (first / trial.trace).read_text("utf8")
    failed = False
    next_dir = await run(plan, live=True, attempt="network_retry")
    assert first != next_dir and records(first)[0] == trial
    t = records(next_dir)[0]
    assert t.trial_id == trial.trial_id and t.mode == "live" and t.status == "failed"
    assert t.usage["all"]["cached_input_tokens"] == 4 and t.counts["http_requests"] == 2
    assert t.stages["construction"]["main"]["input_tokens"] == 11
    assert analyze(next_dir)["profiles"]["off"]["all"]["tokens"] == 30
    assert analyze(next_dir)["profiles"]["off"]["token_per_success"] is None
    assert report(next_dir)["overall"]["executed"] == 1


def test_consistency_and_cost_boundaries():
    from evals.analysis import delta, repeat_summary, tokens

    r = repeat_summary([[True, False], [True, True], [True]], 2)
    assert r["inconsistent"] == 1 and r["complete"] == 2 and r["average"] == 0.75
    assert r["pass_at_k"]["rate"] == 1 and r["pass_power_k"]["rate"] == 0.5
    assert repeat_summary([[True, True, False]], 3)["pass_power_k"]["rate"] == 0
    assert delta(0, 4)["relative"] is None
    assert tokens(dict(input_tokens=None, output_tokens=4)) is None


@PUBLIC
def test_formal_plan_and_fingerprint():
    import json

    from evals.formal import TARGET, plan

    data = plan()
    frozen = json.loads(TARGET.read_text("utf8"))
    # Historical Test remains executable only on its exact original source.
    # Pin both source trees independently and compare every other plan field.
    assert (
        frozen["code_sha256"]
        == bfcl.fingerprint(frozen["files"])
        == "3eed954ff34d755bebf30ad25b7ae123f45fd3a2dc3d924b4e9bfb8e2add9253"
    )
    # Phase 21.1 changes only the workspace batch preflight. Check both trees.
    phase195 = dict(data["files"])
    phase195["src/agent_harness/subagents/manager.py"] = (
        "f8c356e94fa154270c0b6ca0c8c68ad0b47b5d819a595456f00169c8d46822ee"
    )
    assert (
        bfcl.fingerprint(phase195)
        == "70a7a71d04030245c934ffdb09ddab16a61682ab4a9b195844e8ca561ff55307"
    )
    # Phase 19 (63eeeaf) remains pinned independently of workspace support.
    phase19 = {
        k: v
        for k, v in phase195.items()
        if not k.startswith("src/agent_harness/workspaces/")
    }
    phase19.update(
        {
            "src/agent_harness/agent/agent.py": "69e3961015b9dc87b335192cc34c1b8f916dbeeead0932b15b1360b673fae6b2",
            "src/agent_harness/agent/context.py": "db92fc205645bd94227825d6715fa5dd2744909cf5ade93bf36da9e5b1abbfe7",
            "src/agent_harness/agent/loop.py": "1ab261e608137fb77b0d0e176a34723a12bac7189b16485478c9eb8bce239587",
            "src/agent_harness/orchestration/dynamic.py": "2ac5fab755057bc028a25a631f4cf2a0f34dd146da1de8c81b23f9d993c614ce",
            "src/agent_harness/orchestration/runner.py": "fd25aaec0851b1760866f6caaaef5009e5b096caf3a483fcc636b06bec183a6b",
            "src/agent_harness/orchestration/specs.py": "a856d2e6de5fefcf35342876a507ee20d9ba1bcef88f302572b9b0a6deddad40",
            "src/agent_harness/orchestration/state.py": "dee3c58526afe2d05756f3c10706129fcb1bbe4291c4bb419d396e792a52ed5b",
            "src/agent_harness/orchestration/types.py": "cf574c4d7d1a4097f3744315005f95a0f0797e16fd04dc89f77a1622e09b10a5",
            "src/agent_harness/subagents/factory.py": "637cbd7b67f9ae1517f120ed0526c674380027837e5f697ca35c8442f2ebd2f3",
            "src/agent_harness/subagents/manager.py": "4d22432520d26921eb5bfcbc216b9630fc50d80fc7a8acda07da6c3787230cb1",
            "src/agent_harness/subagents/tools.py": "6aead23d7dd87d8ed672cb5c11310f522f28434d80f026fa5e1286656f7b949c",
            "src/agent_harness/subagents/types.py": "dbf6f1fe1d02c8f67c7f32b986bfd7c84c4203f3653963300ff1b61aa0f1b210",
            "src/agent_harness/tools/builtins/__init__.py": "6fa578e25b12649d1bd633b9e66dedcc92d666a2d430005c704621ea3081dd5f",
        }
    )
    assert (
        bfcl.fingerprint(phase19)
        == "03b5bdfe01db13c573bfc4e6f82705f9e72a92d8bacf3ce27cd36589b7cda487"
    )
    # Check the Phase 18 manifest independently, restoring only the two
    # pre-extension hashes from ea8b8e6. The new tree has its own pin.
    previous = {
        name: digest
        for name, digest in phase19.items()
        if not name.startswith("src/agent_harness/orchestration/")
    }
    previous["src/agent_harness/agent/agent.py"] = (
        "36d8fec3db836ce1fb6a50db14fa5d2196d7662653c677429cb073120b7dbad6"
    )
    previous["src/agent_harness/subagents/manager.py"] = (
        "a40341fefd8de23b7b3e40eed3f8878f7837907503b2ed25c3b0a5ef4b50027e"
    )
    assert (
        bfcl.fingerprint(previous)
        == "8ff410725a5f4a30bd67777c66ee1ccb4fc25443371acba28f547ffed7c00fb3"
    )
    assert (
        data["code_sha256"]
        == bfcl.fingerprint(data["files"])
        == "db54486d7e71c8f9d2cce59c733371348a120942de219c3e5db2c853bef4a8a9"
    )
    changed = {
        k
        for k in data["files"].keys() | frozen["files"].keys()
        if data["files"].get(k) != frozen["files"].get(k)
    }
    assert changed and all(k.startswith("src/agent_harness/") for k in changed)
    assert data == {
        **frozen,
        "files": data["files"],
        "code_sha256": data["code_sha256"],
    }
    from evals.benchmark import locked

    with pytest.raises(ValueError, match="lock mismatch"):
        locked("e3", True)
    assert data["live_primary"] == 336 and data["live_extra"] == 108
    assert all(p["config"]["split"] == "test" for p in data["experiments"].values())
    assert len(data["experiments"]["e2_20"]["case_ids"]) == 3


@pytest.mark.asyncio
async def test_formal_execution_blocked():
    with pytest.raises(ValueError):
        await run(pilot("test_e5"))
