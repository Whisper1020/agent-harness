"""Deterministic plan-only Test export. No runner, client, or credentials."""

import argparse
import json

from .bfcl import PIN, ROOT, digest, fingerprint
from .dataset import prepare
from .drivers import effective_config, resolve
from .reporting import write_json

TARGET = ROOT / "datasets" / "formal-plan.json"
CONFIGS = ROOT / "examples" / "pilot"


def hashes(paths):
    return {
        p.relative_to(ROOT).as_posix(): digest(p.read_bytes().replace(b"\r\n", b"\n"))
        for p in sorted(paths)
    }


def plan():
    locked = ROOT / "datasets/manifest.json"
    dataset = json.loads(locked.read_text("utf8"))
    files = hashes([*(ROOT / "src").rglob("*.py"), ROOT / "pyproject.toml"])
    runs = {}
    primary = 0
    for path in sorted(CONFIGS.glob("test_*.json")):
        p = prepare(path)
        cfg = p.config
        if (
            cfg.split != "test"
            or cfg.repetitions != 3
            or cfg.order != "balanced"
            or any(c.split != "test" for c in p.cases.values())
        ):
            raise ValueError("Invalid Test plan")
        key = path.stem.removeprefix("test_")
        applicable = dataset["suites"][cfg.suite]["ids"]
        expected = {
            name
            for name, split in applicable.items()
            if split == "test"
            and (
                cfg.catalog_size != 20
                or dataset["catalogs"][name.removeprefix("e2_")]["20"]["applicable"]
            )
        }
        if set(p.cases) != expected or cfg.mode != ("mock" if key == "e5" else "live"):
            raise ValueError("Test coverage mismatch")
        if key in ("e1", "e2", "e3", "e4"):
            primary += len(p.trials)
        runs[key] = dict(
            config=cfg.model_dump(exclude={"output_dir"}),
            config_sha256=p.config_hash,
            dataset_sha256=p.fingerprint,
            case_ids=list(p.cases),
            effective={
                f"{t.case_id}/{t.profile}": effective_config(
                    *resolve(p, t), mode=cfg.mode
                )
                for t in p.trials
                if t.repetition == 1
            },
            order=[t.model_dump() for t in p.trials],
        )
    expected_counts = {
        "e1": 90,
        "e2": 90,
        "e3": 66,
        "e4": 90,
        "e5": 45,
        "e2_20": 18,
        "e2_500": 90,
    }
    if (
        primary != 336
        or {k: len(v["order"]) for k, v in runs.items()} != expected_counts
    ):
        raise ValueError("Matrix drift")
    return dict(
        phase="16.4",
        execution="plan_only",
        dataset_version=dataset["version"],
        dataset_lock=hashes([locked]),
        code_sha256=fingerprint(files),
        files=files,
        bfcl=PIN,
        configs=hashes(CONFIGS.glob("test_*.json")),
        trials=expected_counts,
        live_primary=primary,
        live_extra=108,
        deterministic=45,
        protocol="openai-responses",
        provider="openai",
        model="gpt-6.2-sol",
        settings=dict(
            temperature=None,
            reasoning_effort=None,
            main_output=8192,
            request_timeout=120,
            wait_idle_timeout=120,
            transport_retries=0,
        ),
        scoring=dict(
            bfcl="official projection + independent execution evidence",
            strict="all required checks and completion",
            valid="success, failed, timeout, budget",
            missing="missing scores count against end-to-end projection",
            consistency="complete triples only: any success and all successes",
            pair="case_id + repetition; right minus left; exclude preset memory",
            costs="main + summary + extraction + consolidation; all tokens / successes only if complete",
            timing="full trial seconds, linear percentiles",
            failures=[
                "model_execution",
                "incomplete",
                "budget",
                "harness",
                "evaluator",
                "provider",
                "infrastructure",
                "cancelled",
            ],
        ),
        limitations=[
            "cache uncontrolled",
            "20-tool subset only",
            "500-tool results reported separately",
            "E5 deterministic",
            "not a leaderboard submission",
        ],
        experiments=runs,
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("build", "verify"))
    args = parser.parse_args()
    data = plan()
    if args.action == "build":
        write_json(TARGET, data)
    elif json.loads(json.dumps(data)) != json.loads(TARGET.read_text("utf8")):
        raise ValueError("Test plan has changed")
    print("Test plan only:", data["trials"], data["code_sha256"])


if __name__ == "__main__":
    main()
