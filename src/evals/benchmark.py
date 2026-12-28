"""Explicit frozen Test entry point. Only the seven complete, locked groups may run."""

import argparse
import asyncio
import json
from pathlib import Path

from . import formal, reliable
from .dataset import prepare
from .live import LiveClient
from .mock import MockClient

GROUPS = ("e1", "e2", "e2_20", "e2_500", "e3", "e4", "e5")


def locked(group, live):
    if group not in GROUPS or live != (group != "e5"):
        raise ValueError("Select the frozen group and its explicit execution mode")
    expected = reliable.read(formal.TARGET)
    if json.loads(json.dumps(formal.plan())) != expected:
        raise ValueError("Formal Test lock mismatch")
    plan = prepare(formal.CONFIGS / f"test_{group}.json")
    exp = expected["experiments"][group]
    if (
        plan.config_hash != exp["config_sha256"]
        or plan.fingerprint != exp["dataset_sha256"]
        or [t.model_dump(mode="json") for t in plan.trials] != exp["order"]
    ):
        raise ValueError("Test group changed")
    return plan


async def run(group, root, live):
    plan = locked(group, live)
    parent = Path(root) / group
    parent.mkdir(parents=True, exist_ok=True)
    plan.config.output_dir = str(parent)
    with reliable.lock(parent):
        dirs = [p for p in parent.iterdir() if p.is_dir()]
        if len(dirs) > 1 or any(not (p / "manifest.json").exists() for p in dirs):
            raise ValueError("Ambiguous Test run")
        resume = dirs[0].name if dirs else None
        result = await reliable._execute_plan(
            plan,
            LiveClient if live else MockClient,
            resume,
            asyncio.sleep,
            formal_test=True,
        )
        states = reliable.status(result)
        print(group, states, flush=True)
        return not any(
            states.get(k)
            for k in ("running", "interrupted", "pending", "retryable_invalid")
        )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("group", choices=GROUPS)
    parser.add_argument("--root", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--live", action="store_true")
    mode.add_argument("--mock", action="store_true")
    args = parser.parse_args()
    if not asyncio.run(run(args.group, args.root, args.live)):
        raise SystemExit(2)


if __name__ == "__main__":
    main()
