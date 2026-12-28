"""Resolve datasets once and freeze the serial execution plan."""

import hashlib
import json
import random
from dataclasses import dataclass
from pathlib import Path

from pydantic import TypeAdapter

from agent_harness.config import AppConfig, load_config

from .schemas import EvalCase, ExperimentConfig, Label, TraceRule, Trial


def unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return obj


def load_cases(path, *, suite=None):
    data = Path(path).read_bytes()
    text = data.decode("utf-8-sig")
    raw = (
        [
            json.loads(line, object_pairs_hook=unique)
            for line in text.splitlines()
            if line.strip()
        ]
        if Path(path).suffix == ".jsonl"
        else json.loads(text, object_pairs_hook=unique)
    )
    if not isinstance(raw, list) or not raw:
        raise ValueError("Expected nonempty case collection")
    if suite in ("e1", "e2", "e3", "e3a"):
        from .public import materialize

        raw = [materialize(r) for r in raw]
    cases = [EvalCase.model_validate(row) for row in raw]
    if len(set(c.case_id for c in cases)) != len(cases):
        raise ValueError("Duplicate case ID")
    return cases, hashlib.sha256(data).hexdigest()


@dataclass
class Plan:
    config: ExperimentConfig
    models: AppConfig
    cases: dict[str, EvalCase]
    trials: list[Trial]
    fingerprint: str
    external: dict
    config_hash: str


def prepare(path, *, external=None, verify_freeze=True):
    from .drivers import DRIVERS
    from .environment import ENVIRONMENTS
    from .schemas import ExternalRule, StateRule

    path = Path(path)
    cfg = ExperimentConfig.model_validate(
        json.loads(path.read_text("utf-8-sig"), object_pairs_hook=unique)
    )
    if cfg.mode == "live" and (
        cfg.suite not in ("e1", "e2", "e3", "e4", "e5")
        or cfg.split is None
        or cfg.order != "balanced"
        or not verify_freeze
    ):
        raise ValueError("Live evaluation is disabled")
    models = load_config(path.parent / cfg.models_file)
    model = models.select_model(cfg.model_alias)
    for label in (model.id, model.provider):
        TypeAdapter(Label).validate_python(label)
    if cfg.window and model.context_window and cfg.window > model.context_window:
        raise ValueError("Cannot expand model capacity")
    if cfg.suite:
        from .suites import prepare_suite

        external = prepare_suite(cfg, model, models.providers[model.provider])
        if cfg.mode == "live":
            from .live import check_model

            check_model(model, models.providers[model.provider])
            if cfg.suite == "e5" and cfg.case_ids != ["e5_start_stream"]:
                raise ValueError("Only the stream cancellation probe may run live")
        if verify_freeze:
            from .suites import check_frozen

            check_frozen(cfg, path)
    cases, fingerprint = load_cases(path.parent / cfg.dataset, suite=cfg.suite)
    if set(cfg.case_ids) - {c.case_id for c in cases} or set(cfg.categories) - {
        c.category for c in cases
    }:
        raise ValueError("Unknown selector")
    chosen = {}
    for c in cases:
        if (
            (cfg.case_ids and c.case_id not in cfg.case_ids)
            or (cfg.categories and c.category not in cfg.categories)
            or (cfg.split and c.split != cfg.split)
        ):
            continue
        if cfg.suite == "e2" and cfg.catalog_size == 20:
            from .bfcl import docs

            if len(docs(c.benchmark.original_id)) > 20:
                continue
        if cfg.suite:
            expected = {
                "e1": "bfcl",
                "e2": "bfcl",
                "e3": "bfcl",
                "e3a": "bfcl",
                "e3c": "ledger",
                "e4a": "release",
                "e4": "project",
                "e5": "fault",
            }[cfg.suite]
            if c.environment_id != expected:
                raise ValueError("Wrong suite")
        elif c.environment_id != "inventory":
            raise ValueError("Select the matching suite")
        env = ENVIRONMENTS.get(c.environment_id)
        if not env or c.fixture_id not in env.fixtures or c.scenario_id not in DRIVERS:
            raise ValueError("Unknown environment, fixture or driver")
        DRIVERS[c.scenario_id].validate(c.steps)
        for rule in c.checks:
            if isinstance(rule, ExternalRule) and not callable(
                (external or {}).get(rule.evaluator_id)
            ):
                raise ValueError("Unknown evaluator")
            if (
                isinstance(rule, TraceRule)
                and rule.tool
                and rule.tool not in env.tool_names
            ):
                raise ValueError("Unknown trace tool")
            if isinstance(rule, StateRule) and rule.field not in env.fields:
                raise ValueError("Unknown state field")
        chosen[c.case_id] = c
    if not chosen:
        raise ValueError("No matching cases")
    identity = dict(
        **({"version": "16.3.0"} if cfg.suite else {}),
        config=cfg.model_dump(exclude={"dataset", "models_file", "output_dir"}),
        model=model.model_dump(),
        protocol=models.providers[model.provider].api_protocol,
    )
    config_hash = hashlib.sha256(
        json.dumps(identity, sort_keys=True).encode()
    ).hexdigest()
    trials = []
    for c in chosen.values():
        for rep in range(1, cfg.repetitions + 1):
            key = f"{cfg.seed}/{c.case_id}/{rep}"
            seed = int(hashlib.sha256(key.encode()).hexdigest()[:12], 16)
            for p in cfg.profiles:
                digest = hashlib.sha256(
                    f"{cfg.experiment_id}/{key}/{p.name}/{config_hash}/{fingerprint}".encode()
                ).hexdigest()
                trials.append(
                    Trial(
                        trial_id="t" + digest[:24],
                        profile=p.name,
                        case_id=c.case_id,
                        repetition=rep,
                        seed=seed,
                        budget=cfg.budget.limit(c.budget),
                    )
                )
    if cfg.order == "balanced":
        # Rotate the initial profile by case and repetition, then shuffle blocks.
        n = len(cfg.profiles)
        blocks = []
        for i in range(0, len(trials), n):
            block = trials[i : i + n]
            offset = (
                cfg.seed + i // (n * cfg.repetitions) + block[0].repetition - 1
            ) % n
            blocks.append(block[offset:] + block[:offset])
        random.Random(cfg.seed).shuffle(blocks)
        trials = [t for block in blocks for t in block]
    if cfg.order == "shuffle":
        random.Random(cfg.seed).shuffle(trials)
    return Plan(
        cfg, models, chosen, trials, fingerprint, dict(external or {}), config_hash
    )
