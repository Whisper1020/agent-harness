"""Reproduce Dev views without replacing the original attempts."""

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path

from evals.analysis import (
    analyze,
    cost,
    fraction,
    memory,
    official,
    paired,
    repeat_summary,
)
from evals.metrics import diagnostics
from evals.reporting import write_json
from evals.schemas import TrialResult


def index(folder):
    meta = json.loads((folder / "manifest.json").read_text("utf8"))
    if meta["configuration"]["split"] != "dev" or not meta["ended"]:
        raise ValueError("Only complete Dev run directories")
    key = meta["suite"]
    if key == "e2":
        key += f"_{meta['configuration']['catalog_size']}"
    if key == "e5" and meta["mode"] == "live":
        key += "_stream"
    rows = [
        TrialResult.model_validate_json(x)
        for x in (folder / "results.jsonl").read_text("utf8").splitlines()
    ]
    return key, meta, rows


def view(rows, k):
    groups = {}
    for p in sorted({t.profile for t in rows}):
        data = [t for t in rows if t.profile == p]
        valid = [t for t in data if t.valid]
        ids = sorted({t.case_id for t in data})

        def repeats(fn):
            return repeat_summary(
                [[fn(t) for t in valid if t.case_id == case] for case in ids], k
            )

        groups[p] = dict(
            cost=cost(data),
            strict=fraction(sum(t.success for t in valid), len(valid)),
            repetitions=repeats(lambda t: t.success),
            diagnostics=diagnostics(data),
            official_repetitions=repeats(
                lambda t: t.status in ("success", "failed") and official(t) == 1
            )
            if any(t.counts.get("bfcl_trial") for t in data)
            else None,
            incomplete=[t.trial_id for t in data if not t.valid],
            memory=memory(valid) if p in ("off", "full", "retrieval") else None,
        )
    comparisons = [
        paired(rows, left, right)
        for left, right in (
            ("direct", "deferred"),
            ("history", "compression"),
            ("off", "full"),
        )
        if left in groups and right in groups
    ]
    return dict(profiles=groups, comparisons=comparisons)


def summarize(folders):
    runs = {}
    initial = defaultdict(dict)
    repeats = {}
    replacements = {}
    checks = {}
    totals = defaultdict(list)
    sources = {}
    for folder in folders:
        key, meta, rows = index(folder)
        run_id = meta["run_id"]
        if run_id != folder.name or run_id in runs:
            raise ValueError("Ambiguous run")
        study = analyze(folder)
        write_json(folder / "study.json", study)
        runs[run_id] = dict(
            key=key,
            attempt=meta["attempt"],
            started=meta["started"],
            ended=meta["ended"],
            mode=meta["mode"],
            planned=len(meta["trials"]),
            executed=len(rows),
            statuses=dict(Counter(t.status for t in rows)),
            config=meta["config_sha256"],
            dataset=meta["dataset_sha256"],
        )
        for t in rows:
            if meta["attempt"] == "initial":
                if t.trial_id in initial[key]:
                    raise ValueError("Repeated initial trial")
                initial[key][t.trial_id] = t
                repeats[key] = meta["configuration"]["repetitions"]
                sources[t.trial_id] = run_id
                label = "main" if key in ("e1", "e2_100", "e3", "e4") else key
            else:
                label = "network_recheck"
                checks.setdefault(t.trial_id, []).append((meta["attempt"], run_id, t))
            totals[label].append(t)
    for trial_id, items in checks.items():
        origin = sources[trial_id]
        key = runs[origin]["key"]
        t = initial[key][trial_id]
        previous = t
        for i, (attempt, rid, row) in enumerate(sorted(items), 1):
            if (
                i > 2
                or previous.status != "infrastructure"
                or previous.reason != "network"
                or attempt != f"network_retry_{i}_{origin}"
                or any(
                    runs[origin][k] != runs[rid][k]
                    for k in ("key", "config", "dataset", "mode")
                )
                or row.config != t.config
                or row.seed != t.seed
                or row.initial != t.initial
            ):
                raise ValueError("Unmatched network recheck")
            previous = row
            if row.valid:
                replacements[trial_id] = (rid, row)
    groups = {}
    for name, by_id in initial.items():
        original = list(by_id.values())
        complete = [
            replacements[t.trial_id][1] if t.trial_id in replacements else t
            for t in original
        ]
        groups[name] = dict(
            initial=view(original, repeats[name]),
            with_rechecks=view(complete, repeats[name]),
            attempts=[
                dict(
                    id=t.trial_id,
                    case=t.case_id,
                    profile=t.profile,
                    repetition=t.repetition,
                    first=sources[t.trial_id],
                    rechecks=[i[1] for i in sorted(checks.get(t.trial_id, []))],
                    selected=replacements[t.trial_id][0]
                    if t.trial_id in replacements
                    else sources[t.trial_id],
                )
                for t in original
            ],
        )
    return dict(
        runs=runs, groups=groups, consumption={k: cost(v) for k, v in totals.items()}
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("folders", type=Path, nargs="+")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    write_json(args.output, summarize(args.folders))
