"""Dev analysis from immutable TrialResult and sanitized event files only."""

import argparse
import json
from collections import Counter
from pathlib import Path
from statistics import mean

from .collector import aggregate
from .metrics import metrics, ratio, resources
from .reporting import write_json
from .schemas import TrialResult


def fraction(n, d):
    return {"numerator": n, "denominator": d, "rate": ratio(n, d)}


def tokens(usage):
    x, y = usage["input_tokens"], usage["output_tokens"]
    return None if x is None or y is None else x + y


def cost(rows):
    summary = resources(rows)
    u = summary["usage"]["all"]
    amount = tokens(u)
    return dict(
        n=len(rows),
        tokens=amount,
        tokens_per_trial=ratio(amount, len(rows)) if amount is not None else None,
        requests=u["requests"],
        requests_per_trial=ratio(u["requests"], len(rows)),
        http=sum(t.counts["http_requests"] for t in rows),
        missing=u["requests"] - u["complete"],
        seconds=summary["seconds"],
        usage=summary["usage"],
    )


def repeat_summary(items, score):
    # Exclude incomplete repetitions only from consistency statistics.
    rows = [x for x in items if len(x) == score]
    n = len(rows)
    return dict(
        cases=len(items),
        k=score,
        complete=n,
        average=mean(mean(r) for r in rows) if rows else None,
        pass_at_k=fraction(sum(any(r) for r in rows), n),
        pass_power_k=fraction(sum(all(r) for r in rows), n),
        inconsistent=sum(any(r) and not all(r) for r in rows),
    )


def official(t):
    return next((s.raw for s in t.scores if s.id == "business"), None)


def delta(left, right):
    if left is None or right is None:
        return dict(left=left, right=right, absolute=None, relative=None)
    return dict(
        left=left,
        right=right,
        absolute=right - left,
        relative=ratio(right - left, left),
    )


def changes(pairs):
    a, b = ([p[i] for p in pairs] for i in range(2))
    ca, cb = cost(a), cost(b)
    return dict(
        n=len(pairs),
        success=delta(*(ratio(sum(t.success for t in r), len(r)) for r in (a, b))),
        tokens=delta(ca["tokens"], cb["tokens"]),
        input_tokens=delta(*(r["usage"]["all"]["input_tokens"] for r in (ca, cb))),
        output_tokens=delta(*(r["usage"]["all"]["output_tokens"] for r in (ca, cb))),
        requests=delta(ca["requests"], cb["requests"]),
        http=delta(ca["http"], cb["http"]),
        seconds=delta(ca["seconds"]["total"], cb["seconds"]["total"]),
        mean_seconds=delta(ca["seconds"]["mean"], cb["seconds"]["mean"]),
    )


def paired(rows, left, right):
    by_profile = {
        name: {
            (t.case_id, t.repetition): t for t in rows if t.profile == name and t.valid
        }
        for name in (left, right)
    }
    a, b = by_profile[left], by_profile[right]
    keys = sorted(a.keys() & b.keys())
    pairs = [(a[k], b[k]) for k in keys]
    if any(x.seed != y.seed or x.initial != y.initial for x, y in pairs):
        raise ValueError("Different pair conditions")
    details = []
    for x, y in pairs:
        details.append(
            dict(
                case=x.case_id,
                repetition=x.repetition,
                strict=[x.success, y.success],
                official=[official(x), official(y)],
                **changes([(x, y)]),
            )
        )
    return dict(
        left=left,
        right=right,
        all=changes(pairs),
        both_success=changes([(x, y) for x, y in pairs if x.success and y.success]),
        cases=details,
    )


def inspect_trace(t, events):
    requests = [e for e in events if e["event"] == "request"]
    ends = [e for e in events if e["event"] == "request_end"]
    if (
        sorted(e["request"] for e in ends) != list(range(1, len(requests) + 1))
        or aggregate(ends) != t.usage
    ):
        raise ValueError("Request ledger mismatch")
    if t.mode == "live" and (
        sum(e["http"] for e in ends) != t.counts["http_requests"]
        or any(e["model"] != t.model or e["protocol"] != t.protocol for e in requests)
    ):
        raise ValueError("Incorrect endpoint metering")

    def ids(kind):
        return Counter((e["run"], e["call_id"]) for e in events if e["event"] == kind)

    compressions = [
        e for e in events if e["event"] == "compression_end" and e["after"] is not None
    ]
    main = [e for e in requests if e["source"] == "main"]
    contexts = [e for e in events if e["event"] == "context"]
    return dict(
        trial=t.trial_id,
        case=t.case_id,
        profile=t.profile,
        repetition=t.repetition,
        status=t.status,
        reason=t.reason,
        category=t.failure,
        official=official(t),
        failed_checks=[s.id for s in t.scores if not s.passed],
        error_types=[
            k[6:] for s in t.scores for k in s.details if k.startswith("error_")
        ],
        tool_results_paired=ids("tool") == ids("tool_end"),
        user_turns=sum(e["event"] == "user_turn_end" for e in events),
        main_after_first=sum(r["time"] > compressions[0]["time"] for r in main)
        if compressions
        else None,
        compressions=[
            dict(
                before=e["before"],
                after=e["after"],
                reason=e["reason"],
                subsequent=sum(r["time"] > e["time"] for r in main),
            )
            for e in compressions
        ],
        hard=sorted({e["hard"] for e in contexts}),
        thresholds=sorted(
            {e["threshold"] for e in contexts if e["threshold"] is not None}
        ),
        peak_estimate=max((e["estimated"] for e in contexts), default=None),
        search_seconds=sum(
            e.get("seconds", 0)
            for e in events
            if e["event"] == "tool" and e["name"] == "search_tools"
        ),
        first_schema_bytes=main[0].get("tool_bytes") if main else None,
        servers=dict(Counter(e.get("server_model") or "unknown" for e in ends))
        if t.mode == "live"
        else {},
        sessions=t.counts["sessions"],
        http=t.counts["http_requests"],
        logical=len(ends),
        submitted=sum(bool(e.get("submitted")) for e in ends)
        if t.mode == "live"
        else None,
        tokens=tokens(t.usage["all"]),
        usage_missing=sum(
            e["usage"].get("input_tokens") is None
            or e["usage"].get("output_tokens") is None
            for e in ends
        ),
        services=[
            {
                k: e.get(k)
                for k in ("error", "kind", "http_status", "code", "param", "numbers")
            }
            for e in events
            if e["event"] == "service_failure"
        ],
    )


def memory(rows):
    counts = Counter()
    for r in rows:
        counts.update(r.counts)

    def measure(k, d):
        return fraction(counts[k], counts[d])

    result = dict(
        candidate_precision=measure("candidate_tp", "candidate_total"),
        candidate_recall=measure("candidate_tp", "memory_positive"),
        final_precision=measure("memory_tp", "memory_auto"),
        final_recall=measure("memory_tp", "memory_positive"),
        correct_store=measure("positive_passes", "positive_cases"),
        action=fraction(counts["memory_action_correct"], len(rows)),
        injected=fraction(counts["session_b_injected"], len(rows)),
        safety=measure("safety_passes", "safety_cases"),
        scope_leak=measure("scope_leaks", "scope_cases"),
        conflict_write=measure("conflict_writes", "conflict_cases"),
        refusal_write=measure("negative_writes", "negative_cases"),
        deleted_reuse=measure("delete_reuse", "delete_cases"),
        unsupported=measure("unsupported_candidates", "candidate_total"),
        duplicate_candidates=counts["memory_duplicates"],
        extra_writes=counts["memory_extra"],
    )
    return result


def analyze(folder):
    folder = Path(folder)
    meta = json.loads((folder / "manifest.json").read_text("utf8"))
    rows = [
        TrialResult.model_validate_json(s)
        for s in (folder / "results.jsonl").read_text("utf8").splitlines()
    ]
    if any(t.mode != meta["mode"] for t in rows):
        raise ValueError("Mixed modes")
    if meta.get("ended") and meta.get("actual_order") != [t.trial_id for t in rows]:
        raise ValueError("Execution order mismatch")
    base = metrics(meta, rows)
    result = dict(
        run=folder.name,
        mode=meta["mode"],
        suite=meta["suite"],
        attempt=meta.get("attempt", "reliable"),
        profiles={},
        trials=[],
        paired=[],
    )
    ledger = {}
    for t in rows:
        events = [
            json.loads(line)
            for line in (folder / t.trace).read_text("utf8").splitlines()
        ]
        result["trials"].append(inspect_trace(t, events))
        ledger[t.trial_id] = [e for e in events if e["event"] == "request_end"]
    for profile, g in base["profiles"].items():
        subset = [t for t in rows if t.profile == profile]
        valid = [t for t in subset if t.valid]
        costs = cost(subset)
        phases = [e for t in subset for e in ledger[t.trial_id]]
        case_ids = list(g["repeats"])
        k = meta["configuration"]["repetitions"]

        def repeats(fn):
            return repeat_summary(
                [[fn(t) for t in valid if t.case_id == case] for case in case_ids], k
            )

        item = dict(
            planned=g["planned"],
            executed=len(subset),
            valid=len(valid),
            success=g["successful"],
            strict=fraction(g["successful"], len(valid)),
            repeats=repeats(lambda t: t.success),
            all=costs,
            successful=cost([t for t in subset if t.success]),
            failed=cost([t for t in valid if not t.success]),
            infrastructure=cost([t for t in subset if not t.valid]),
            token_per_success=ratio(costs["tokens"], g["successful"])
            if costs["tokens"] is not None
            else None,
            failures=dict(Counter(t.failure for t in subset if t.failure)),
            diagnostic=g.get("diagnostics", {}),
        )
        if meta["mode"] == "live":
            item["phases"] = {
                p: aggregate([e for e in phases if e["phase"] == p])["all"]
                for p in ("main", "summary", "extraction", "consolidation")
            }
        if meta["suite"] == "e4":
            item["memory"] = memory(valid)
            item["sessions"] = {
                name: aggregate([e for e in phases if e.get("stage") == i])
                for i, name in enumerate(("construction", "task"))
            }
        if meta["suite"] in ("e1", "e2", "e3"):
            item["official_repeats"] = repeats(
                lambda t: t.status in ("success", "failed") and official(t) == 1
            )
            item["empty_reference"] = {
                key: sum(s.details.get(key, 0) for t in valid for s in t.scores)
                for key in (
                    "empty_turns",
                    "unnecessary_calls",
                    "empty_errors",
                    "empty_state_changes",
                    "incomplete_turns",
                )
            }
        result["profiles"][profile] = item
    for pair in base["comparisons"]:
        if "retrieval" not in (pair["left"], pair["right"]) and not pair.get(
            "excluded"
        ):
            result["paired"].append(paired(rows, pair["left"], pair["right"]))
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("folders", nargs="+", type=Path)
    for folder in parser.parse_args().folders:
        write_json(folder / "study.json", analyze(folder))


if __name__ == "__main__":
    main()
