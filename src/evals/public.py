"""Multi-turn result bridge. Full business evidence never depends on context projection."""

import json
import re
from collections import Counter

from agent_harness.agent.management import estimate_message
from agent_harness.core.messages import (
    AssistantMessage,
    TextBlock,
    ToolCallBlock,
    ToolResultMessage,
    UserMessage,
)

from . import bfcl
from .evidence import discovery_runs, error_kind, verify_business


def materialize(row):
    data = dict(row)
    task = data["benchmark"]["original_id"]
    if data["benchmark"]["version"] != bfcl.PIN:
        raise ValueError("Wrong BFCL revision")
    data["steps"] = bfcl.steps(task)
    return data


def prehistory():
    """Completed, unrelated archive runs, with paired tools. No business API or labels."""
    for i in range(72):
        code = f"log-{i:03d}"
        site = ("north", "south", "east", "west")[i % 4]
        item = ("parcel", "instrument", "container", "pallet", "crate")[i % 5]
        units = 8 + i * 3
        damaged = i % 7
        payload = dict(
            site=site,
            batch=code,
            item=item,
            inspected=units,
            damaged=damaged,
            disposition="hold for review" if damaged else "released",
            shelf=i % 13,
        )

        def block(text):
            return [TextBlock(text=text)]

        yield UserMessage(
            id=f"u{i}",
            content=block(
                f"Check the completed warehouse audit for {code} in the {site} district. How many {item} units passed inspection? Summarize the disposition."
            ),
        )
        yield AssistantMessage(
            id=f"a{i}",
            content=[
                ToolCallBlock(
                    id=code, name="archive_inspection", arguments={"batch": code}
                )
            ],
            stop_reason="tool_calls",
        )
        yield ToolResultMessage(
            id=f"r{i}",
            tool_call_id=code,
            tool_name="archive_inspection",
            content=block(json.dumps(payload)),
        )
        yield AssistantMessage(
            id=f"s{i}",
            content=block(
                f"{units - damaged} of {units} passed. The {site} warehouse recorded {damaged} damaged. Status: {payload['disposition']}. This audit is closed."
            ),
            stop_reason="stop",
        )


def seed_history(agent, trace):
    history = list(prehistory())
    agent.load_history(history)
    trace.add(
        "preset",
        messages=len(history),
        estimate=sum(map(estimate_message, history)),
        digest=bfcl.fingerprint([m.model_dump(exclude={"timestamp"}) for m in history]),
    )


def decoded(rows, names):
    turns = []
    invalid = 0
    for row in rows:
        if row["event"] == "run_start":
            turns.append([])
        if row["event"] == "batch":
            turns[-1].append([])
        if row["event"] == "tool" and row["name"] != "search_tools":
            if row["name"] in names:
                turns[-1][-1].append((row["name"], row["args"]))
            else:
                invalid += 1
    return turns, invalid


def empty_diagnostics(evidence, reference, names):
    # Official checker skips these turns. Keep diagnostics orthogonal to raw and strict.
    from .evidence import error_kind

    current = -1
    before = evidence.initial.get("state")
    empty = False
    result = dict(
        empty_turns=0, unnecessary_calls=0, empty_errors=0, empty_state_changes=0
    )
    for row in evidence.rows:
        if row["event"] == "run_start":
            current += 1
            empty = current < len(reference) and not reference[current]
            result["empty_turns"] += int(empty)
        elif row["event"] == "tool" and empty and row["name"] in names:
            result["unnecessary_calls"] += 1
            result["empty_errors"] += int(bool(error_kind(row)))
        elif row["event"] == "user_turn_end":
            result["empty_state_changes"] += int(
                empty and before is not None and before != row["state"]
            )
            before = row["state"]
    return result


def grade(meta, evidence):
    task = meta.original_id
    names = {d["name"] for d in bfcl.docs(task)}
    turns, foreign = decoded(evidence.rows, names)
    stops = [r["stop"] for r in evidence.rows if r["event"] == "run_end"]
    result = bfcl.official(
        task,
        turns,
        terminated=len(stops) != len(turns) or any(s != "completed" for s in stops),
    )
    reference = bfcl.reference_batches(task)
    target = {n for turn in reference for batch in turn for n, _ in batch}
    tools = [r for r in evidence.rows if r["event"] == "tool"]
    searches = [r for r in tools if r["name"] == "search_tools"]
    requests = [
        r for r in evidence.rows if r["event"] == "request" and r["source"] == "main"
    ]

    runs = Counter()
    for counts in discovery_runs(evidence.rows, reference):
        runs.update(counts)
    activated = set()
    for s in searches:
        following = next(
            (
                r
                for r in requests
                if r.get("run") == s.get("run") and r["turn"] > s["turn"]
            ),
            None,
        )
        if following:
            activated.update(
                set(s.get("scheduled", [])).intersection(following["tools"])
            )
    checks = verify_business(task, evidence.rows, evidence.final)
    if checks["recovered_errors"] and result["valid"]:
        # A corrected attempt must not supply a required response solely via a
        # rejected (but syntactically valid) projected business call.
        clean, _ = decoded(
            [
                r
                for r in evidence.rows
                if r["event"] != "tool" or r["name"] not in names or not error_kind(r)
            ],
            names,
        )
        checks["recovery_mismatch"] = int(not bfcl.official(task, clean)["valid"])
    else:
        checks["recovery_mismatch"] = 0
    details = dict(
        **empty_diagnostics(evidence, reference, names),
        incomplete_turns=max(0, len(reference) - sum(s == "completed" for s in stops)),
        business_turns=len(turns),
        foreign_calls=foreign,
        **checks,
        **runs,
        searches=len(searches),
        reference_targets=len(target),
        reference_hits=len(target & activated),
        nonreference_discovered=len(activated - target),
        activated=len(activated),
        search_turn_requests=sum(
            any(
                s.get("turn") == r.get("turn") and s.get("run") == r.get("run")
                for s in searches
            )
            for r in requests
        ),
        search_input=sum(
            r["estimated_input"]
            for r in requests
            if any(
                s.get("turn") == r.get("turn") and s.get("run") == r.get("run")
                for s in searches
            )
        ),
        initial_tools=len(requests[0]["tools"]) if requests else 0,
        final_tools=len(requests[-1]["tools"]) if requests else 0,
        missing_results=len(result.get("details", {}).get("missing_items", [])),
    )
    error = result.get("error_type")
    if error:
        if result.get("execution_result"):
            details["failed_turn"] = len(result["execution_result"])
        details["error_" + re.sub("[^a-zA-Z0-9_]", "_", error)[:57]] = True
        match = re.search(r"turn (\d+)", str(result.get("error_message", "")))
        if match:
            details["failed_turn"] = int(match[1]) + 1
    raw = bool(result["valid"])
    return (
        raw
        and not (
            foreign
            or any(
                checks[k]
                for k in (
                    "search_errors",
                    "unrecovered_errors",
                    "recovery_mismatch",
                    "output_mismatch",
                    "state_mismatch",
                )
            )
        ),
        float(raw),
        details,
    )


def inspect_capacity(model, provider, task, size):
    from agent_harness.agent.management import estimate
    from agent_harness.llm.adapters.openai_responses import request_for
    from agent_harness.llm.types import ContextPolicy, ModelContext, RequestOptions

    from .catalog import catalog_info, registry

    reg = registry(task, bfcl.instances(task), size)
    names = reg.list_names()
    tools = reg.select(names).get_definitions()
    first = UserMessage(content=[TextBlock(text=bfcl.steps(task)[0])])
    ctx = ModelContext(messages=[first], tools=tools)
    opt = RequestOptions()
    request = request_for(model, provider, ctx, opt)
    if len(request["tools"]) != len(set(names)):
        raise ValueError("Catalog mismatch")
    cost = estimate(ctx, model, opt, ContextPolicy(), provider=provider)
    return dict(
        **catalog_info(task, names),
        reference_positions={
            n: names.index(n) + 1
            for turn in bfcl.reference_batches(task)
            for batch in turn
            for n, _ in batch
        },
        original=len(bfcl.docs(task)),
        actual=len(names),
        applicable=len(names) == size,
        estimated_tools=cost.tools,
        hard=cost.hard,
        exceeds_context=cost.total > cost.hard,
        wire=bfcl.fingerprint(request["tools"]),
    )


_SENSITIVE = re.compile(
    r"account_id|binding_card|credit_card|phone_number|password|passcode|secret|token|credential|api[_-]?key|authorization|bearer|sk-[A-Za-z0-9]{8}|[\w.+-]+@[\w.-]+",
    re.I,
)


def redact(row):
    # Only persist public task text from tool calls after filtering mock account fields.
    clean = dict(row)
    for k in ("args", "output", "text", "answer"):
        if k in clean and _SENSITIVE.search(str(clean[k])):
            clean[k] = "[redacted]"
    return clean
