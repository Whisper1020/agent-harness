"""Projection-only compaction planning and request accounting."""

import pytest
from pydantic import ValidationError

from agent_harness.agent.progress import CompactionEnd
from agent_harness.core.messages import TextBlock
from agent_harness.llm.errors import ContextOverflow
from agent_harness.llm.types import ContextPolicy
from tests.test_context_management import fixture_agent, reply, seed, user


def outcomes(events):
    return [e for e in events if isinstance(e, CompactionEnd)]


def configure(a, **options):
    a.set_config(
        a._config.model_copy(
            update={
                "context": ContextPolicy(
                    keep_recent_tokens=1, summary_tokens=100, **options
                )
            }
        )
    )


def test_low_watermark_is_bounded_and_serializable():
    for x in [0, 101, False]:
        with pytest.raises(ValidationError):
            ContextPolicy(low_watermark_percent=x)
    for n in [70, 80, 90]:
        policy = ContextPolicy(low_watermark_percent=n)
        assert ContextPolicy.model_validate(policy.model_dump()) == policy


@pytest.mark.asyncio
async def test_watermark_partition_and_growth():
    a, c, sums = fixture_agent([reply() for _ in range(5)], window=20000)
    configure(a, safety_margin=17900)
    a.set_system_prompt("fixed " * 780)
    a.append_message(user("old " * 900))
    events = []
    for i in range(3):
        assert (await a.run("required", on_progress=events.append)).completed
    first, *rest = outcomes(events)
    assert first.returned and first.after and first.after > first.plan.low == 1600
    assert (
        first.summary_seconds >= 0
        and first.plan.summary_input
        and first.usage.input_tokens == 3
    )
    for event in outcomes(events):
        p = event.plan
        assert (
            sum(
                (
                    p.systems,
                    p.schemas,
                    p.instructions,
                    p.skills,
                    p.batches,
                    p.recent,
                    p.previous,
                    p.older,
                    p.other,
                )
            )
            == p.before
        )
        assert p.instructions and p.schemas and p.high == 2000
    assert rest and all(
        e.plan.skip == "debounce" and not e.model_calls and e.usage is None
        for e in rest
    )
    assert len(sums) == 1
    a.append_message(user("more " * 400))
    r = await a.run("continue", on_progress=events.append)
    assert (
        r.completed
        and len(sums) == 2
        and r.summary_calls == 1
        and outcomes(events)[-1].plan.previous
    )


@pytest.mark.asyncio
async def test_low_gain_does_not_block_overflow_or_manual():
    a, c, sums = fixture_agent([ContextOverflow("limit"), reply()], window=8000)
    configure(a, safety_margin=6900, max_attempts_per_turn=1)
    a.set_system_prompt("x" * 4000)
    a.append_message(user("small " * 18))
    events = []
    result = await a.run("required", on_progress=events.append)
    first, recovery = outcomes(events)
    assert first.plan.skip == "low_gain" and not first.model_calls
    assert result.completed and recovery.reason == "overflow" and len(sums) == 1
    a.append_message(user("history " * 120))
    await a.compact()
    assert len(sums) == 2 and a.last_compaction.reason == "manual"


@pytest.mark.asyncio
async def test_failed_projection_debounce_and_reset():
    a, c, sums = fixture_agent([reply() for _ in range(4)], window=10000)
    configure(a, safety_margin=7900)
    a.set_system_prompt("x" * 8000)
    seed(a)

    async def incomplete(*args):
        return reply(TextBlock(text="unfinished"), reason="length")

    c.complete = incomplete
    events = []
    for i in range(2):
        assert (await a.run("next", on_progress=events.append)).completed
    first, second = outcomes(events)
    assert first.returned and first.after is None and first.model_calls == 1
    assert second.plan.skip == "debounce" and not second.returned
    a.set_model(a._config.model.model_copy(update={"id": "changed"}))
    assert (await a.run("next", on_progress=events.append)).summary_calls == 1
    a.load_history(a.state.messages)
    assert (await a.run("next", on_progress=events.append)).summary_calls == 1


@pytest.mark.asyncio
async def test_schema_pressure_with_no_history_never_calls_summary():
    a, c, sums = fixture_agent([reply()], window=4000, margin=3890)
    events = []
    r = await a.run("keep", on_progress=events.append)
    (e,) = outcomes(events)
    assert (
        r.completed
        and e.plan.skip == "no_older_history"
        and not sums
        and not r.summary_calls
    )
    assert e.plan.schemas > e.plan.high and e.plan.hard == 3900


@pytest.mark.asyncio
async def test_rejected_summary_still_charges_and_hard_limit_wins():
    from agent_harness.core.messages import Usage

    a, c, _ = fixture_agent([reply(), reply()], window=8000, margin=7000)
    seed(a)
    a.set_system_prompt("x" * 3400)

    async def too_long(*args):
        return reply(
            TextBlock(text="no " * 900), usage=Usage(input_tokens=280, output_tokens=90)
        )

    c.complete = too_long
    events = []
    r = await a.run("one", on_progress=events.append)
    assert r.completed and not r.compaction_successes
    assert r.summary_calls == 1 and r.summary_usage.output_tokens == 90
    (e,) = outcomes(events)
    assert e.returned and e.usage.input_tokens == 280 and not e.after
    r = await a.run("p" * 32000, on_progress=events.append)
    assert r.stop_reason == "context_error" and r.summary_calls == 1
    assert outcomes(events)[-1].plan.skip is None and len(c.contexts) == 1


@pytest.mark.asyncio
async def test_summary_capacity_and_protected_task():
    a, c, sums = fixture_agent([reply()], window=4000, margin=3500)
    # Simulate extra framing of a tool-free auxiliary request.
    from dataclasses import replace

    from agent_harness.agent.management import estimate

    def overhead(ctx, model, options, policy):
        u = estimate(ctx, model, options, policy)
        return replace(u, overhead=5000) if not ctx.tools else u

    a._estimator = overhead
    seed(a)
    events = []
    r = await a.run("protected " * 30, on_progress=events.append)
    (e,) = outcomes(events)
    assert e.plan.skip == "summary_capacity" and e.plan.summary_input > 3900
    assert e.plan.instructions and r.completed and not sums and not r.summary_calls
