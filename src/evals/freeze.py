"""Deterministic import. The candidate pass never calls a model or a scorer."""

import json
import random
from collections import Counter

from . import bfcl as b
from .catalog import registry


def write(path, value):
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n",
        encoding="utf8",
        newline="\n",
    )


def candidates():
    used = set()
    selected = []
    audit = {}
    for category, (dev, test) in b.CATEGORIES.items():
        eligible = []
        for task, row in sorted(b.records(category).items()):
            if not set(row["involved_classes"]) <= b.ALLOWED:
                audit[task] = "unsupported_backend"
                continue
            if task.split("_")[-1] in used:
                audit[task] = "shared_family"
                continue
            try:
                turns = b.reference_batches(task)
                if len(b.steps(task)) != len(turns) or not any(turns):
                    raise ValueError("Bad turn count")
                reg = registry(task, b.instances(task), 0)
                for turn in turns:
                    for batch in turn:
                        for name, args in batch:
                            reg.get(name).validator.validate(args)
            except (KeyError, ValueError, TypeError):
                audit[task] = "invalid_mapping"
                continue
            eligible.append(task)
            audit[task] = "eligible_not_drawn"
        random.Random("162/" + category).shuffle(eligible)
        for task in eligible.copy():
            if len(b.steps(task)) < 2:
                eligible.remove(task)
                audit[task] = "single_user_turn"
        if len(eligible) < dev + test:
            raise ValueError("Insufficient eligible cases")
        for index, task in enumerate(eligible[: dev + test]):
            used.add(task.split("_")[-1])
            split = "dev" if index < dev else "test"
            audit[task] = split
            selected.append(
                dict(
                    task=task,
                    split=split,
                    initial=b.fingerprint(b.entry(task)),
                    reference=b.fingerprint(b.reference(task)),
                )
            )
    return selected, audit


def build():
    selected, audit = candidates()
    print(Counter(audit.values()))
    write(b.PUBLIC / "candidates.json", audit)
    write(b.PUBLIC / "splits.json", selected)


async def manifest():
    from pathlib import Path
    from tempfile import TemporaryDirectory

    from .audit import capacity, reference_replay
    from .dataset import prepare
    from .public import prehistory

    selected, audit = candidates()
    if selected != json.loads(
        (b.PUBLIC / "splits.json").read_text()
    ) or audit != json.loads((b.PUBLIC / "candidates.json").read_text()):
        raise ValueError("Selection drift")
    manifest = dict(
        version="16.3.0",
        instrumentation_revision=5,
        supplements={},
        seed=162,
        pin=b.PIN,
        files={},
        suites={},
        families={},
        catalogs={},
        selection=dict(Counter(audit.values())),
    )
    manifest["history"] = b.fingerprint(
        [m.model_dump(exclude={"timestamp"}) for m in prehistory()]
    )
    ids = set()
    src = {s["task"]: s["split"] for s in selected}
    if len({task.rsplit("_", 1)[-1] for task in src}) != 40:
        raise ValueError("Family overlap")

    def track(path):
        manifest["files"][path.relative_to(b.ROOT).as_posix()] = b.digest(
            path.read_bytes().replace(b"\r\n", b"\n")
        )

    for p in (
        *b.PUBLIC.glob("*.json"),
        b.ROOT / "examples/providers.toml",
        *(b.ROOT / "examples/baseline").glob("*.json"),
        *(b.ROOT / "examples/pilot").glob("*.json"),
        *(b.ROOT / "src/evals").glob("*.py"),
    ):
        track(p)
    with TemporaryDirectory() as directory:
        splits = {
            "e1": (10, 30),
            "e2": (5, 15),
            "e3": (4, 11),
            "e4": (5, 10),
            "e5": (5, 15),
            "e3a": (4, 11),
            "e3c": (1, 3),
            "e4a": (1, 4),
        }
        for suite, (dev, test) in splits.items():
            i = int(suite[1])
            (path,) = (b.ROOT / "examples/evaluation").glob(suite + "_*.json")
            plan = prepare(path, verify_freeze=False)
            model = plan.models.select_model(plan.config.model_alias)
            provider = plan.models.providers[model.provider]
            track(path)
            track((path.parent / plan.config.dataset).resolve())
            counts = Counter(c.split for c in plan.cases.values())
            if counts != dict(dev=dev, test=test) or ids.intersection(plan.cases):
                raise ValueError("Split or case collision")
            ids.update(plan.cases)
            manifest["supplements" if len(suite) > 2 else "suites"][suite] = dict(
                split=counts,
                ids={k: c.split for k, c in plan.cases.items()},
                config=plan.config_hash,
                profiles=[p.name for p in plan.config.profiles],
                trials=len(plan.trials),
            )
            for c in plan.cases.values():
                if c.benchmark:
                    task = c.benchmark.original_id
                    if src[task] != c.split or c.case_id != suite + "_" + task:
                        raise ValueError("Derived split mismatch")
                    manifest["families"].setdefault(
                        task, dict(split=c.split, children=[])
                    )
                    if suite == "e3a":
                        if "e3_" + task not in manifest["suites"]["e3"]["ids"]:
                            raise ValueError("Unmatched natural case")
                        continue
                    if i == 1:
                        manifest["families"][task]["turns"] = await reference_replay(
                            task, Path(directory)
                        )
                    else:
                        if not task.startswith(
                            "multi_turn_base_" if i == 2 else "multi_turn_long_context_"
                        ):
                            raise ValueError("Wrong parent")
                        manifest["families"][task]["children"].append(c.case_id)
                    if i == 2:
                        manifest["catalogs"][task] = {
                            str(size): await capacity(
                                task, size, model, provider, Path(directory)
                            )
                            for size in (20, 100, 500)
                        }
    return manifest


def main():
    import argparse
    import asyncio

    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("verify", "build", "select"))
    action = parser.parse_args().action
    if action == "select":
        return build()
    result = asyncio.run(manifest())
    target = b.ROOT / "datasets/manifest.json"
    if action == "build":
        write(target, result)
    elif result != json.loads(target.read_text("utf8")):
        raise ValueError(
            "Frozen dataset differs. Inspect changes before creating a new version."
        )
    print(
        "Verified 110 primary + 24 supplemental cases, 40 reference replays and 60 catalog checks."
    )


if __name__ == "__main__":
    main()
