"""Evidence checks independent of the official projected BFCL checker."""

import json
from collections import Counter
from copy import deepcopy

from . import bfcl
from .catalog import execute_business, state_hash


def error_kind(row):
    if row.get("error") in ("invalid_arguments", "permission_denied"):
        return row["error"]
    if not row.get("executed") or row.get("permission") != "allowed":
        return "unexecuted"
    output = row.get("output")
    if (
        row["status"] != "success"
        or not isinstance(output, str)
        or output.startswith("Error during execution:")
    ):
        return "execution_errors"
    try:
        payload = json.loads(output)
    except ValueError:
        return None
    if isinstance(payload, dict) and payload.get("error"):
        return "business_error_count"
    return None


def verify_business(task, rows, final):
    """Check the real execution path, including state after each user turn.

    Only a subsequent, changed call in a later batch of the same Run may
    recover a side-effect-free business rejection or validation failure.
    """
    objects = bfcl.instances(task)
    funcs = bfcl.methods(task, objects)
    stats = Counter(
        dict.fromkeys(
            (
                "business_error_count",
                "execution_errors",
                "invalid_arguments",
                "permission_denied",
                "unexecuted",
                "recovered_errors",
                "unrecovered_errors",
                "output_mismatch",
                "state_mismatch",
                "search_errors",
                "business_errors",
            ),
            0,
        )
    )
    pending = {}
    turn_open = False
    batch = 0
    for row in rows:
        event = row["event"]
        if event == "run_start":
            stats["state_mismatch"] += int(turn_open)
            turn_open = True
            pending.clear()
        elif event == "batch":
            batch += 1
        elif event == "user_turn_end":
            stats["state_mismatch"] += int(
                not turn_open or state_hash(objects) != row.get("state")
            )
            turn_open = False
        elif event == "tool":
            name = row["name"]
            if name == "search_tools":
                stats["search_errors"] += int(
                    row["status"] != "success" or not row.get("executed")
                )
                continue
            if name not in funcs:
                continue
            kind = error_kind(row)
            args = row["args"]
            before = state_hash(objects)
            if row.get("executed"):
                expected = execute_business(funcs[name], deepcopy(args))
                stats["output_mismatch"] += int(row.get("output") != expected)
            if kind:
                stats[kind] += 1
                stats["business_errors"] += 1
                if kind in (
                    "invalid_arguments",
                    "business_error_count",
                ) and before == state_hash(objects):
                    pending.setdefault(name, []).append((batch, args))
            else:
                attempts = pending.get(name, [])
                for i, (when, old) in enumerate(attempts):
                    if when < batch and old != args:
                        attempts.pop(i)
                        stats["recovered_errors"] += 1
                        break
    stats["unrecovered_errors"] = stats["business_errors"] - stats["recovered_errors"]
    stats["state_mismatch"] += int(
        turn_open or final.get("state") != state_hash(objects)
    )
    return dict(stats)


def discovery_runs(rows, reference):
    """Join scheduled names to the very next main request within this Run."""
    runs = []
    for r in rows:
        if r["event"] == "run_start":
            runs.append([])
        elif runs:
            runs[-1].append(r)
    for i, turn in enumerate(reference):
        targets = {n for batch in turn for n, _ in batch}
        events = runs[i] if i < len(runs) else []
        requests = [
            r for r in events if r["event"] == "request" and r["source"] == "main"
        ]
        by_turn = {r["turn"]: j for j, r in enumerate(requests)}
        active = {}
        executed = set()
        misses = empty = hits = retries = searches = 0
        waiting = False
        for r in events:
            if r["event"] != "tool" or r.get("turn") not in by_turn:
                continue
            j = by_turn[r["turn"]]
            if r["name"] != "search_tools":
                if r.get("executed") and active.get(r["name"], len(requests)) <= j:
                    executed.add(r["name"])
                continue
            searches += 1
            scheduled = set(r.get("scheduled", []))
            visible = (
                scheduled.intersection(requests[j + 1]["tools"])
                if j + 1 < len(requests)
                else set()
            )
            for n in visible:
                active.setdefault(n, j + 1)
            empty += int(not r.get("matched"))
            if targets & visible:
                hits += 1
                retries += int(waiting)
                waiting = False
            else:
                misses += 1
                waiting = True
        found = targets & active.keys()
        first = min((active[n] + 1 for n in found), default=0)
        yield dict(
            run_targets=len(targets),
            run_hits=len(found),
            run_searches=searches,
            hit_searches=hits,
            empty_searches=empty,
            miss_searches=misses,
            retry_hits=retries,
            run_activated=len(active),
            activated_used=len(executed),
            activated_unused=len(active) - len(executed),
            first_hit_request=first,
            hit_runs=int(bool(first)),
        )
