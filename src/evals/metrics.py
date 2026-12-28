"""Descriptive statistics only. No model or environment dependencies."""

from collections import Counter
from itertools import combinations
from math import ceil, floor
from statistics import mean


def percentile(values, p):
    if not 0 <= p <= 1:
        raise ValueError("Bad percentile")
    if not values:
        return None
    v = sorted(values)
    x = p * (len(v) - 1)
    return v[floor(x)] + (v[ceil(x)] - v[floor(x)]) * (x - floor(x))


def ratio(x, y):
    return x / y if y else None


def resources(rows):
    times = [t.duration for t in rows]
    usage = {}
    for source in ("all", "main", "summary", "memory", "judge"):
        items = [t.usage[source] for t in rows if t.usage[source]["requests"]]
        usage[source] = {}
        for field in (
            "requests",
            "complete",
            "estimated_input",
            "input_tokens",
            "output_tokens",
            "cached_input_tokens",
            "cache_creation_input_tokens",
            "reasoning_tokens",
        ):
            key = "known_" + field if field.endswith("_tokens") else field
            known = [r[key] for r in items if r[key] is not None]
            missing = sum(r.get("missing_" + field, 0) for r in items)
            # Expose known subtotals separately, even on partially metered trials.
            usage[source][field] = None if missing else sum(known)
            if field.endswith("_tokens"):
                usage[source]["known_" + field] = (
                    sum(known) if known or not items else None
                )
                usage[source]["missing_" + field] = missing
        u = usage[source]
        u["coverage"] = ratio(u["complete"], u["requests"])
    counts = Counter()
    for t in rows:
        counts.update(t.counts)
    stages = {}
    for key in sorted({k for t in rows for k in t.timings}):
        values = [t.timings[key] for t in rows if key in t.timings]
        stages[key] = dict(
            n=len(values),
            total=sum(values),
            mean=mean(values),
            p50=percentile(values, 0.5),
            p95=percentile(values, 0.95),
        )
    return dict(
        **({"stage_seconds": stages} if stages else {}),
        trials=len(rows),
        counts=dict(counts),
        usage=usage,
        seconds=dict(
            total=sum(times),
            mean=mean(times) if times else None,
            p50=percentile(times, 0.5),
            p95=percentile(times, 0.95),
        ),
    )


def diagnostics(rows):
    valid = [r for r in rows if r.valid]
    scores = [
        s for r in valid for s in r.scores if s.id == "business" and s.raw is not None
    ]
    counts = Counter()
    for t in valid:
        counts.update(t.counts)
    result = {}
    public = any(r.counts.get("bfcl_trial") for r in rows)
    if scores or public:
        totals = Counter()
        for s in scores:
            totals.update(s.details)
        result["bfcl"] = dict(
            scored=len(scores),
            passed=sum(s.raw for s in scores),
            rate=ratio(sum(s.raw for s in scores), len(scores)),
            errors={k: v for k, v in totals.items() if k.startswith("error_")},
            searches=totals["searches"],
            search_turn_requests=totals["search_turn_requests"],
            estimated_search_input=totals["search_input"],
            recall=ratio(totals["reference_hits"], totals["reference_targets"])
            if totals["searches"]
            else None,
            hits=totals["reference_hits"],
            targets=totals["reference_targets"],
            foreign_calls=totals["foreign_calls"],
            business_errors=totals["business_errors"],
            nonreference_discovered=totals["nonreference_discovered"],
            activated=totals["activated"],
        )
        if public:
            end = sum(
                r.status in ("success", "failed")
                and any(s.id == "business" and s.raw == 1 for s in r.scores)
                for r in valid
            )
            result["bfcl"].update(
                valid=len(valid),
                missing=len(valid) - len(scores),
                coverage=ratio(len(scores), len(valid)),
                benchmark_passes=end,
                benchmark_end_to_end=ratio(end, len(valid)),
                strict_rate=ratio(sum(r.success for r in valid), len(valid)),
                **{
                    k: totals[k]
                    for k in (
                        "invalid_arguments",
                        "business_error_count",
                        "execution_errors",
                        "permission_denied",
                        "unexecuted",
                        "recovery_mismatch",
                        "output_mismatch",
                        "state_mismatch",
                        "recovered_errors",
                        "unrecovered_errors",
                        "search_errors",
                    )
                },
            )
            if counts["discovery_trial"]:
                # A combined diagnostic must not include Direct targets.
                totals = Counter()
                for r in valid:
                    if r.counts.get("discovery_trial"):
                        for score in r.scores:
                            if score.id == "business" and score.raw is not None:
                                totals.update(score.details)
                result["bfcl"].update(
                    hits=totals["reference_hits"],
                    targets=totals["reference_targets"],
                    recall=ratio(totals["reference_hits"], totals["reference_targets"]),
                )
                result["discovery"] = dict(
                    trial_union_recall=ratio(
                        totals["reference_hits"], totals["reference_targets"]
                    ),
                    run_recall=ratio(totals["run_hits"], totals["run_targets"]),
                    search_hit_rate=ratio(
                        totals["hit_searches"], totals["run_searches"]
                    ),
                    mean_first_hit_request=ratio(
                        totals["first_hit_request"], totals["hit_runs"]
                    ),
                    activation_use_rate=ratio(
                        totals["activated_used"], totals["run_activated"]
                    ),
                    **{
                        k: totals[k]
                        for k in (
                            "run_targets",
                            "run_hits",
                            "hit_runs",
                            "first_hit_request",
                            "run_searches",
                            "hit_searches",
                            "empty_searches",
                            "miss_searches",
                            "retry_hits",
                            "run_activated",
                            "activated_used",
                            "activated_unused",
                        )
                    },
                )
    if scores or public or counts["context_trials"]:
        result["context"] = dict(
            triggered=sum(t.counts["compactions"] > 0 for t in valid),
            summary_seconds=sum(t.counts.get("summary_us", 0) for t in valid) / 1e6,
            calls=counts["compactions"],
        )
        if counts["context_trials"]:
            result["context"].update(
                before_first=counts["before_first"],
                mid_task=counts["mid_task"],
                post_success=ratio(
                    counts["after_compression_success"], result["context"]["triggered"]
                ),
                retention_trials=counts["retention_trials"],
                fact_retention=ratio(
                    counts["fact_retained"], counts["retention_trials"]
                ),
                constraint_retention=ratio(
                    counts["constraint_retained"], counts["retention_trials"]
                ),
                repeat_effects=counts["repeat_effects"],
            )
    if "memory_tp" in counts:
        result["memory"] = dict(
            precision=ratio(counts["memory_tp"], counts["memory_auto"]),
            recall=ratio(counts["memory_tp"], counts["memory_positive"]),
            action_success=ratio(counts["memory_action_correct"], len(valid)),
            false_write_rate=ratio(counts["negative_writes"], counts["negative_cases"]),
            cross_scope_rate=ratio(counts["scope_leaks"], counts["scope_cases"]),
            deleted_reuse_rate=ratio(counts["delete_reuse"], counts["delete_cases"]),
            conflict_rate=ratio(counts["conflict_writes"], counts["conflict_cases"]),
            counts={
                k: v
                for k, v in counts.items()
                if k.startswith("memory_")
                or k.endswith(("_cases", "_leaks", "_reuse", "_writes"))
            },
        )
    return result


def group(trials, rows):
    valid = [t for t in rows if t.valid]
    passed = [t for t in rows if t.success]
    partial = sum(
        any(s.passed for s in r.scores if s.required)
        and any(not s.passed for s in r.scores if s.required)
        for r in valid
    )
    return dict(
        **(
            {"diagnostics": diagnostics(rows)}
            if any(r.counts.get("suite_trial") for r in rows)
            else {}
        ),
        planned=len(trials),
        executed=len(rows),
        valid=len(valid),
        successful=len(passed),
        failed=len(valid) - len(passed),
        partial=partial,
        interrupted=sum(t.status == "cancelled" for t in rows),
        infrastructure=sum(t.status == "infrastructure" for t in rows),
        unstarted=len(trials) - len(rows),
        success_rate=ratio(len(passed), len(valid)),
        plan_success=ratio(len(passed), len(trials)),
        plan_completion=ratio(len(rows), len(trials)),
        status=dict(Counter(t.status for t in rows)),
        reasons=dict(Counter(t.reason for t in rows if t.reason)),
        all=resources(rows),
        success_only=resources(passed),
    )


def compare(left, right):
    def index(rows):
        return {(r.case_id, r.repetition): r for r in rows if r.valid}

    a, b = index(left), index(right)
    keys = sorted(a.keys() & b.keys())
    reference = any(
        a[k].counts.get("reference_group", 0) != b[k].counts.get("reference_group", 0)
        for k in keys
    )
    if reference:
        return dict(pairs=0, success=dict(n=0), excluded="different_initial_memory")
    for k in keys:
        if a[k].seed != b[k].seed or a[k].initial != b[k].initial:
            raise ValueError("Unpaired initial state")

    def diff(fn):
        pairs = [(fn(a[k]), fn(b[k])) for k in keys]
        pairs = [(x, y) for x, y in pairs if x is not None and y is not None]
        if not pairs:
            return dict(n=0)
        x, y = map(mean, zip(*pairs))
        return dict(
            n=len(pairs), left=x, right=y, delta=y - x, relative=ratio(y - x, x)
        )

    return dict(
        pairs=len(keys),
        success=diff(lambda r: int(r.success)),
        **(
            {"agent_seconds": diff(lambda r: r.timings.get("agent"))}
            if any(r.timings for r in left + right)
            else {}
        ),
        seconds=diff(lambda r: r.duration),
        requests=diff(lambda r: r.counts["requests"]),
        input_tokens=diff(lambda r: r.usage["all"]["input_tokens"]),
        output_tokens=diff(lambda r: r.usage["all"]["output_tokens"]),
    )


def metrics(meta, rows, *, extensions=None):
    plan = meta["trials"]
    by_id = {t["trial_id"]: t for t in plan}
    if len(by_id) != len(plan) or len(
        {(t["profile"], t["case_id"], t["repetition"]) for t in plan}
    ) != len(plan):
        raise ValueError("Invalid plan")
    seen = set()
    for row in rows:
        fields = row.model_dump()
        if (
            row.trial_id in seen
            or row.trial_id not in by_id
            or any(fields[k] != v for k, v in by_id[row.trial_id].items())
            or row.config != meta["effective"][f"{row.case_id}/{row.profile}"]
            or (row.model, row.protocol) != (meta["model"], meta["protocol"])
        ):
            raise ValueError("Duplicate or foreign trial")
        seen.add(row.trial_id)
    profiles = meta["profiles"]
    grouped = {name: [r for r in rows if r.profile == name] for name in profiles}
    stats = {}
    for name, subset in grouped.items():
        scheduled = [t for t in plan if t["profile"] == name]
        g = group(scheduled, subset)
        repeats = {}
        for case in dict.fromkeys(t["case_id"] for t in scheduled):
            results = [t for t in subset if t.case_id == case]
            k = sum(t["case_id"] == case for t in scheduled)
            passed = sum(t.success for t in results)
            n = sum(t.valid for t in results)
            repeats[case] = dict(
                k=k,
                valid=n,
                successes=passed,
                rate=ratio(passed, n),
                distribution=dict(Counter(t.status for t in results)),
                pass_at_k=(passed > 0 if k == n else None),
                pass_power_k=(passed == k if k == n else None),
            )
        g["repeats"] = repeats
        stats[name] = g
    cases = meta["cases"]
    categories = {}
    for cat in sorted(set(c["category"] for c in cases.values())):
        subset = [r for r in rows if cases[r.case_id]["category"] == cat]
        categories[cat] = group(
            [t for t in plan if cases[t["case_id"]]["category"] == cat], subset
        )
        if extensions and cat in extensions:
            categories[cat]["extra"] = extensions[cat](subset)
    return dict(
        overall=group(plan, rows),
        profiles=stats,
        categories=categories,
        comparisons=[
            dict(left=a, right=b, **compare(grouped[a], grouped[b]))
            for a, b in combinations(profiles, 2)
        ],
    )
