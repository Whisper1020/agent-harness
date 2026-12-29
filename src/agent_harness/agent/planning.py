"""Plan using the already projected input. No hooks, client calls or session reads."""

from dataclasses import dataclass
from hashlib import sha256

from agent_harness.core.messages import (
    AssistantMessage,
    SystemMessage,
    ToolCallBlock,
    ToolResultMessage,
)

from .context import SummaryMessage
from .management import estimate_message, identity, split_history


@dataclass(frozen=True, slots=True)
class CompactionPlan:
    reason: str
    before: int
    high: int | None
    hard: int | None
    low: int | None
    systems: int
    schemas: int
    instructions: int
    skills: int
    batches: int
    recent: int
    previous: int
    older: int
    other: int
    kept_count: int
    older_count: int
    expected_output: int
    expected_release: int
    summary_input: int | None = None
    skip: str | None = None


@dataclass(frozen=True, slots=True)
class Attempt:
    count: int
    digest: bytes
    adopted: bool
    before: int
    after: int | None


def projection_digest(previous, messages):
    h = sha256((previous or "").encode())
    for m in messages:
        h.update(
            m.model_dump_json(exclude={"timestamp", "provider_data", "usage"}).encode()
        )
    return h.digest()


def plan_cut(messages, visible, usage, policy, reason, task, skill_ids, last):
    """Return an atomic history cut and a text-free estimate of its cost."""
    high = usage.threshold
    low = None if high is None else high * policy.low_watermark_percent // 100
    ordinary = (
        reason == "threshold" and usage.remaining is not None and usage.remaining >= 0
    )
    protected = task | skill_ids
    target = policy.keep_recent_tokens or max(1, (high or usage.total) // 4)
    costs = {
        m.id: estimate_message(m)
        for m in visible.messages
        if not isinstance(m, SystemMessage)
    }
    prior = next((m.id for m in messages if isinstance(m, SummaryMessage)), None)
    previous = costs.get(prior, 0)
    if reason == "overflow" or (usage.remaining is not None and usage.remaining < 0):
        target = 0
    elif ordinary and low is not None:
        # Leave space for a summary. A large optional batch can be removed only as a whole.
        variable = sum(
            costs.get(identity(m), 0) for m in messages if identity(m) not in protected
        )
        room = max(0, low - (usage.total - variable) - policy.summary_tokens)
        target = min(target, room + sum(costs.get(k, 0) for k in protected))

    prior, older, kept = split_history(
        messages,
        protected,
        target,
        visible_costs=costs if ordinary else None,
        allow_empty=ordinary,
    )
    old_ids = {identity(m) for m in older}
    kept_ids = {identity(m) for m in kept}
    categories = dict(instructions=0, skills=usage.skills, batches=0, recent=0, older=0)
    for m in visible.messages:
        if isinstance(m, SystemMessage) or m.id == prior:
            continue
        if m.id in skill_ids:
            key = "skills"
        elif m.id in task:
            key = "instructions"
        elif m.id in old_ids:
            key = "older"
        elif m.id not in kept_ids:
            continue
        elif isinstance(m, ToolResultMessage) or (
            isinstance(m, AssistantMessage)
            and any(isinstance(b, ToolCallBlock) for b in m.content)
        ):
            key = "batches"
        else:
            key = "recent"
        categories[key] += costs[m.id]
    systems = usage.systems - usage.skills
    other = usage.total - systems - usage.tools - previous - sum(categories.values())
    amount = categories["older"]
    expected = min(policy.summary_tokens, previous + amount // 4) + 32
    release = max(0, amount + previous - expected)
    skip = None
    if ordinary:
        minimum = max(32, min(4096, high // 20))
        growth = max(32, min(8192, high // 8))
        if not older:
            skip = "no_older_history"
        elif not amount:
            skip = "no_visible_history"
        elif last and last.adopted and amount < growth:
            skip = "debounce"
        elif min(amount, release) < minimum:
            skip = "low_gain"
    plan = CompactionPlan(
        reason,
        usage.total,
        high,
        usage.hard,
        low,
        systems,
        usage.tools,
        previous=previous,
        other=other,
        kept_count=len(kept),
        older_count=len(older),
        expected_output=expected,
        expected_release=release,
        skip=skip,
        **categories,
    )
    return plan, prior, older, kept


def repeated(last, previous, transcript, high):
    if not last or last.adopted or len(transcript) < last.count:
        return False
    if projection_digest(previous, transcript[: last.count]) != last.digest:
        return False
    growth = sum(estimate_message(m) for m in transcript[last.count :])
    return growth < max(32, min(8192, high // 8))
