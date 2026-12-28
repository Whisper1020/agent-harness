import asyncio
import json

import httpx
import pytest

from agent_harness.core.messages import AssistantMessage, Usage
from agent_harness.llm import accounting
from agent_harness.llm.adapters import openai_responses as wire
from agent_harness.llm.client import ModelClient
from agent_harness.llm.errors import (
    ModelAccessError,
    ModelRequestError,
    ModelServiceError,
    ModelStreamError,
)
from agent_harness.llm.events import StreamDoneEvent
from evals import bfcl, reliable
from evals.analysis import inspect_trace
from evals.dataset import prepare
from evals.live import failure
from evals.mock import MockClient, calls, reply
from evals.schemas import TrialResult

public = pytest.mark.skipif(not bfcl.checkout().exists(), reason="BFCL checkout")


def plan_for(tmp_path, suite):
    plan = prepare(bfcl.ROOT / f"examples/baseline/dev_{suite}.json")
    plan.config.output_dir = str(tmp_path)
    plan.config.mode = "mock"
    plan.trials = [
        t
        for t in plan.trials
        if t.profile in {"original", "direct", "history", "minimal"}
    ][:2]
    return plan


@public
@pytest.mark.asyncio
@pytest.mark.parametrize("suite", ["e1", "e2", "e3"])
async def test_minimal_same_inputs_and_official_score(tmp_path, suite):
    plan = plan_for(tmp_path, suite)
    task = plan.cases[plan.trials[0].case_id].benchmark.original_id
    scripts = bfcl.reference_batches(task)
    inputs = []

    class Replay(MockClient):
        def __init__(self, *args):
            super().__init__(*args)
            self.steps = [[c for batch in turn for c in batch] for turn in scripts]
            inputs.append([])

        def probe(self, ctx):
            inputs[-1].append(
                (
                    [t.model_dump() for t in ctx.tools],
                    [
                        (m.role, [b.model_dump(exclude={"id"}) for b in m.content])
                        for m in ctx.messages
                    ],
                )
            )
            turn = self.steps[self.trace.counts["runs"] - 1]
            return calls(turn[0][0], [turn.pop(0)[1]]) if turn else reply("done")

    folder = await reliable.run(plan, client_factory=Replay)
    results = [
        TrialResult.model_validate_json(s)
        for s in (folder / "results.jsonl").read_text("utf8").splitlines()
    ]
    assert len(results) == 2
    for t in results:
        assert t.success, (t.profile, t.reason, t.scores)
        info = inspect_trace(t, list(reliable.events(folder / t.trace)))
        assert (
            info["tool_results_paired"]
            and info["official"]
            and info["user_turns"] == len(scripts)
        )
    assert inputs[0] == inputs[1]
    await reliable.run(plan, client_factory=Replay, resume=folder.name)
    assert len(inputs) == 2


def minimal_plan(tmp_path):
    p = plan_for(tmp_path, "e1")
    p.trials = [next(t for t in p.trials if t.profile == "minimal")]
    return p


@public
@pytest.mark.asyncio
async def test_wire_history_and_negative_score(tmp_path, monkeypatch):
    plan = minimal_plan(tmp_path)
    plan.config.mode = "live"
    requests = []

    async def fake(self, model, context, options):
        accounting.submitted()
        await accounting.http_attempt(None)
        provider = self.config.providers[model.provider]
        data, prefix = wire._build_request(model, provider, context, options)
        requests.append(data)
        if len(requests) == 1:
            items = [
                dict(
                    type="reasoning",
                    id="rs_a",
                    summary=[],
                    encrypted_content="opaque-blob",
                ),
                *[
                    dict(
                        type="function_call",
                        id="fc_" + i,
                        name="nonexistent",
                        call_id=i,
                        arguments="{}",
                    )
                    for i in ("one", "two")
                ],
            ]
            content = wire.blocks(items)
            a = AssistantMessage(
                content=content,
                stop_reason="tool_calls",
                provider_data=wire.private_data(
                    model, provider, prefix, items, content
                ),
            )
        else:
            a = reply("done")
        a.model = model.id
        a.provider = model.provider
        a.usage = Usage(input_tokens=5, output_tokens=2)
        yield StreamDoneEvent(message=a)

    monkeypatch.setattr(ModelClient, "stream", fake)
    folder = await reliable.run(plan, live=True)
    t = TrialResult.model_validate_json((folder / "results.jsonl").read_text("utf8"))
    assert (
        t.status == "failed"
        and t.counts["tool_errors"] == 2
        and t.usage["all"]["input_tokens"] == 5 * len(requests)
    )
    assert requests[0]["tools"] == requests[1]["tools"]
    items = requests[1]["input"]
    assert items[-5]["encrypted_content"] == "opaque-blob"
    assert [r["call_id"] for r in items[-4:]] == ["one", "two", "one", "two"]
    assert all(r["output"].startswith("Tool execution failed") for r in items[-2:])
    assert "opaque-blob" not in (folder / t.trace).read_text("utf8")
    await reliable.run(plan, live=True, resume=folder.name)
    assert len(requests) == t.counts["requests"]


@public
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,expected", [("max_requests", "requests"), ("max_turns", "max_turns")]
)
async def test_limits(tmp_path, field, expected):
    p = minimal_plan(tmp_path)
    setattr(p.trials[0].budget, field, 1)

    class Repeat(MockClient):
        def probe(self, ctx):
            return calls("unknown", [{}])

    folder = await reliable.run(p, client_factory=Repeat)
    t = json.loads((folder / "results.jsonl").read_text("utf8"))
    assert (t["status"], t["reason"], t["counts"]["requests"]) == (
        "budget",
        expected,
        1,
    )
    assert reliable.read(folder / "reliability.json")["retries"] == 0


def test_failure_classification():
    for remote, kind in [
        (httpx.ConnectError("x"), "transport"),
        (httpx.ReadTimeout("x"), "timeout"),
    ]:
        exc = ModelRequestError()
        exc.__context__ = remote
        assert failure(exc)["kind"] == kind
    exc = ModelServiceError("rate")
    exc.__context__ = httpx.HTTPStatusError(
        "x", request=None, response=httpx.Response(429, headers={"Retry-After": "72"})
    )
    exc.__context__.status_code = 429
    assert failure(exc)["retry_after"] == 72
    assert failure(ModelAccessError())["kind"] == "authentication"
    assert (
        failure(ModelStreamError("Responses stream reported failure."))["kind"]
        == "protocol"
    )


@public
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outage,attempts,valid",
    [
        ("transport", 2, 1),
        ("stream", 2, 1),
        ("rate", 3, 0),
        ("auth", 1, 0),
        ("upstream", 2, 1),
    ],
)
async def test_network_and_attempt_ledger(
    tmp_path, monkeypatch, outage, attempts, valid
):
    plan = minimal_plan(tmp_path)
    plan.config.mode = "live"
    clients = []
    waits = []

    async def pause(delay):
        waits.append(delay)

    async def fake(self, model, context, options):
        assert options.max_retries == 0
        if self not in clients:
            clients.append(self)
        accounting.submitted()
        await accounting.http_attempt(None)
        if len(clients) == 1 or outage == "rate":
            if outage == "stream":
                raise ModelStreamError("Responses stream ended without terminal event.")
            if outage == "transport":
                try:
                    raise httpx.ConnectError("x")
                except httpx.ConnectError:
                    raise ModelRequestError() from None
            if outage == "auth":
                raise ModelAccessError()
            raise ModelServiceError(outage)
        a = reply("done")
        a.usage = Usage(input_tokens=5, output_tokens=2)
        yield StreamDoneEvent(message=a)

    monkeypatch.setattr(ModelClient, "stream", fake)
    folder = await reliable.run(plan, live=True, sleep=pause)
    ledger = reliable.read(folder / "reliability.json")
    assert len(waits) == attempts - 1 and len(clients) == attempts
    assert ledger["selected_valid"]["attempts"] == valid
    assert ledger["all_attempts"]["unknown_attempts"] == attempts - valid
    assert ledger["all_attempts"]["known_input_tokens"] == (
        ledger["selected_valid"]["known_input_tokens"] if valid else None
    )
    assert len({a["attempt_id"] for a in ledger["attempts"]}) == attempts
    assert all(
        c.trace.requests[0]["estimated_input"]
        == clients[0].trace.requests[0]["estimated_input"]
        for c in clients
    )
    reliable.rebuild(folder)
    assert reliable.read(folder / "reliability.json") == ledger


@pytest.mark.asyncio
@pytest.mark.parametrize("after", [False, True])
async def test_crash_recovery_and_isolated_writes(tmp_path, monkeypatch, after):
    plan = prepare(bfcl.ROOT / "examples/eval_demo.json")
    plan.config.output_dir = str(tmp_path)
    plan.trials = [next(t for t in plan.trials if t.case_id == "reserve")]
    original = reliable.finish

    def crash(work, start, result):
        if after:
            original(work, start, result)
        raise RuntimeError("loss")

    monkeypatch.setattr(reliable, "finish", crash)
    with pytest.raises(RuntimeError, match="loss"):
        await reliable.run(plan)
    monkeypatch.setattr(reliable, "finish", original)
    folder = next(tmp_path.iterdir())
    for _ in range(2):
        await reliable.run(plan, resume=folder.name)
    ledger = reliable.read(folder / "reliability.json")
    assert ledger["retries"] == int(not after)
    assert len((folder / "results.jsonl").read_text("utf8").splitlines()) == 1
    result = TrialResult.model_validate_json(
        (folder / "results.jsonl").read_text("utf8")
    )
    assert result.final["writes"] == 1
    assert ledger["all_attempts"]["known_input_tokens"] == result.usage["all"][
        "input_tokens"
    ] * (2 - after)
    plan.trials[0].seed += 1
    with pytest.raises(ValueError, match="identity"):
        await reliable.run(plan, resume=folder.name)


@pytest.mark.asyncio
async def test_cancel_and_resume(tmp_path):
    plan = prepare(bfcl.ROOT / "examples/eval_demo.json")
    plan.config.output_dir = str(tmp_path)
    plan.trials = plan.trials[:2]

    class Cancel(MockClient):
        async def stream(self, *args):
            raise asyncio.CancelledError()
            yield

    with pytest.raises(asyncio.CancelledError):
        await reliable.run(plan, client_factory=Cancel)
    folder = next(tmp_path.iterdir())
    assert reliable.status(folder) == {"interrupted": 1, "pending": 1}
    await reliable.run(plan, client_factory=MockClient, resume=folder.name)
    assert len(reliable.read(folder / "reliability.json")["attempts"]) == 3


@pytest.mark.asyncio
async def test_recovery_lock_and_partial_journal(tmp_path):
    with reliable.lock(tmp_path):
        with pytest.raises(OSError), reliable.lock(tmp_path):
            pass
    rows = [
        dict(event="request", request=1, source="main", estimated_input=20),
        dict(event="http_attempt", request=1),
        dict(
            event="request_end",
            request=1,
            source="main",
            estimated_input=20,
            usage=dict(input_tokens=8, output_tokens=3),
        ),
        dict(event="request", request=2, source="summary", estimated_input=30),
        dict(event="http_attempt", request=2),
    ]
    (tmp_path / "journal.jsonl").write_bytes(
        b"".join((json.dumps(r) + "\n").encode() for r in rows) + b'{"event":"\xe4'
    )
    usage, http = reliable.partial(tmp_path)
    assert (
        http == 2
        and usage["complete"] == 1
        and usage["known_input_tokens"] == 8
        and usage["input_tokens"] is None
    )


@pytest.mark.asyncio
async def test_attempt_integrity_and_report_rebuild(tmp_path):
    from evals.analysis import analyze

    plan = prepare(bfcl.ROOT / "examples/eval_demo.json")
    plan.config.output_dir = str(tmp_path)
    plan.trials = plan.trials[:1]
    folder = await reliable.run(plan)
    before = analyze(folder)
    (folder / "results.jsonl").write_text("torn", encoding="utf8")
    reliable.rebuild(folder)
    assert analyze(folder) == before
    p = next(folder.glob("attempts/*/commit.json"))
    data = reliable.read(p)
    data["http"] += 1
    reliable.write_json(p, data)
    with pytest.raises(ValueError, match="Damaged"):
        await reliable.run(plan, resume=folder.name)


@pytest.mark.asyncio
async def test_resume_rejects_changed_configuration_and_code(tmp_path, monkeypatch):
    plan = prepare(bfcl.ROOT / "examples/eval_demo.json")
    plan.config.output_dir = str(tmp_path)
    plan.trials = plan.trials[:1]
    folder = await reliable.run(plan)
    plan.config.seed += 1
    with pytest.raises(ValueError, match="identity"):
        await reliable.run(plan, resume=folder.name)
    plan.config.seed -= 1
    monkeypatch.setattr(reliable, "hashes", lambda paths: {"source": "changed"})
    with pytest.raises(ValueError, match="identity"):
        await reliable.run(plan, resume=folder.name)
