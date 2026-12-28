"""Bounded network-only Dev recheck. Explicit --live required."""

import argparse
import asyncio
import json
from collections import defaultdict
from pathlib import Path

from evals.dataset import prepare
from evals.runner import run


def select(folder, attempt):
    def read(path):
        return json.loads(path.read_text("utf8"))

    def results(d):
        return [
            json.loads(line)
            for line in (d / "results.jsonl").read_text("utf8").splitlines()
        ]

    original = read(folder / "manifest.json")
    if (
        not original["ended"]
        or original["attempt"] != "initial"
        or original["mode"] != "live"
        or original["configuration"]["split"] != "dev"
    ):
        raise ValueError("Expected a completed live Dev experiment")
    key = original["config_sha256"]
    plans = [prepare(p) for p in Path(__file__).parent.glob("dev_*.json")]
    (plan,) = [p for p in plans if p.config_hash == key]
    history = defaultdict(list)
    for row in results(folder):
        history[row["trial_id"]].append(row)
    for d in folder.parent.glob("*/manifest.json"):
        meta = read(d)
        if meta.get("attempt") not in (
            "network_retry_1_" + folder.name,
            "network_retry_2_" + folder.name,
        ):
            continue
        if not meta["ended"] or meta["config_sha256"] != key:
            raise ValueError("Incomplete or inconsistent attempt")
        for row in results(d.parent):
            history[row["trial_id"]].append(row)

    def eligible(t):
        previous = history[t.trial_id]
        return len(previous) == attempt and all(
            r["status"] == "infrastructure"
            and r["reason"] == "network"
            and r["seed"] == t.seed
            for r in previous
        )

    plan.trials = [t for t in plan.trials if eligible(t)]
    return plan


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("folder", type=Path)
    parser.add_argument("--live", action="store_true", required=True)
    args = parser.parse_args()
    for n in (1, 2):
        p = select(args.folder, n)
        if not p.trials:
            continue
        print("network", n, len(p.trials), flush=True)
        folder = await run(
            p, live=True, attempt=f"network_retry_{n}_" + args.folder.name
        )
        print(folder, flush=True)


if __name__ == "__main__":
    asyncio.run(main())
