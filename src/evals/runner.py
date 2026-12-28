"""Serial, single-attempt evaluation with one independent workspace per trial."""

import asyncio
import json
import os
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from agent_harness.llm.errors import ModelError

from .collector import Collector, aggregate
from .drivers import DRIVERS, effective_config, resolve
from .environment import ENVIRONMENTS
from .evaluators import Evidence, evaluate
from .mock import MockClient
from .reporting import manifest, now, report, write_json
from .schemas import TraceRule, TrialResult


def classify(stop, exhausted, scores):
    if exhausted:
        return "budget", exhausted
    if stop in ("max_turns", "context_error", "length"):
        return "budget", stop
    if stop == "tool_timeout":
        return "timeout", stop
    if stop == "cancelled":
        return "cancelled", stop
    if stop in (
        "model_error",
        "internal_error",
        "configuration_error",
        "protocol_error",
        "persistence_error",
    ):
        return "infrastructure", stop
    if stop != "completed":
        return "failed", stop or "incomplete"
    if any(s.required and not s.passed for s in scores):
        return "failed", "grading"
    return "success", None


async def execute(plan, trial, folder, external, client_factory, *, journal=None):
    case = plan.cases[trial.case_id]
    exposure, config, memory = resolve(plan, trial)
    protocol = plan.models.providers[config.model.provider].api_protocol
    trace = Collector(journal)
    env = client = None
    initial = {}
    final = {}
    scores = []
    setup_ok = False
    cleanup_ok = True
    status = "infrastructure"
    reason = phase = "setup"
    deadline = asyncio.timeout(trial.budget.seconds)
    try:
        async with deadline:
            env = ENVIRONMENTS[case.environment_id](trial.seed, case.fixture_id)
            profile = next(p for p in plan.config.profiles if p.name == trial.profile)
            env.suite = plan.config.suite
            env.preset = profile.preset_memory
            if case.environment_id == "bfcl":
                env.task = case.benchmark.original_id
                env.size = plan.config.catalog_size
                trace.public = True
            if env.suite in ("e4", "e4a"):
                env.evidence_text = case.steps[0]
            with trace.timed("setup"):
                await env.setup(memory)
                initial = await env.snapshot()
            if trace.public and env.size:
                trace.add(
                    "catalog", names=env.registry.list_names(), **env.catalog_info
                )
            setup_ok = True
            phase = "runtime"
            client = client_factory(plan.models, trace, trial.budget)
            client.suite = env.suite
            if env.suite == "e5":
                client.fault_probe = env.probe
            with trace.timed("scenario"):
                if trial.profile == "minimal" and plan.config.experiment_id.startswith(
                    "study_"
                ):
                    from .minimal import run as minimal

                    answer = await minimal(case.steps, env, config, client)
                else:
                    answer = await DRIVERS[case.scenario_id].run(
                        case.steps,
                        env,
                        exposure,
                        config,
                        client,
                        plan.config.model_alias,
                    )
            induced = (
                env.suite == "e5"
                and env.triggered
                and not asyncio.current_task().cancelling()
            )
            if trace.stop == "cancelled" and not induced:
                raise asyncio.CancelledError
            if trace.stop == "completed" and not client.exhausted:
                trace.verify()
            if trace.failed:
                raise RuntimeError("Observation failure")
            phase = "snapshot"
            final = await env.snapshot()
            phase = "evaluator"
            with trace.timed("grading"):
                if env.suite == "e2":
                    from . import bfcl
                    from .evidence import discovery_runs

                    runs = [r["run"] for r in trace.rows if r["event"] == "run_start"]
                    for i, diag in enumerate(
                        discovery_runs(trace.rows, bfcl.reference_batches(env.task)), 1
                    ):
                        trace.add(
                            "discovery_run",
                            run_index=i,
                            observed_run=runs[i - 1] if i <= len(runs) else None,
                            **diag,
                        )
                scores = evaluate(
                    case, Evidence(answer, initial, final, trace.rows), external
                )
            if env.suite in ("e4", "e4a") and profile.auto_add:
                from .schemas import Score

                scores.append(
                    Score(
                        id="automatic_origin",
                        required=True,
                        passed=final["auto"] == final["prior"],
                    )
                )
            status, reason = classify(
                "completed" if induced and trace.stop == "cancelled" else trace.stop,
                client.exhausted,
                scores,
            )
            if deadline.expired():
                status, reason = "timeout", phase
    except asyncio.CancelledError:
        status, reason = (
            ("timeout", phase) if deadline.expired() else ("cancelled", "cancelled")
        )
    except TimeoutError:
        if deadline.expired() and phase == "runtime":
            status, reason = "timeout", phase
        else:
            reason = phase
    except ModelError:
        if getattr(client, "exhausted", None):
            status, reason = "budget", client.exhausted
        else:
            reason = "model_error"
    except Exception:
        reason = phase
    finally:
        if setup_ok and not final and phase == "runtime":
            try:
                async with asyncio.timeout(1):
                    final = await env.snapshot()
            except asyncio.CancelledError:
                status, reason = "cancelled", "cancelled"
            except Exception:
                trace.add("snapshot_error")
        try:
            if env:
                async with asyncio.timeout(5):
                    with trace.timed("cleanup"):
                        await env.teardown()
        except asyncio.CancelledError:
            status, reason = "cancelled", "cancelled"
            cleanup_ok = False
        except Exception:
            cleanup_ok = False
        if trace.cleanup_failed:
            cleanup_ok = False
        if not cleanup_ok and status != "cancelled":
            trace.add("cleanup_error", prior_status=status, prior_reason=reason)
            status, reason = "infrastructure", "cleanup"
    service = getattr(client, "last_failure", None)
    failure = None
    if service and status in ("success", "failed") and not client.exhausted:
        status = "infrastructure"
    if status == "infrastructure":
        if service and reason not in ("cleanup", "snapshot", "setup", "evaluator"):
            reason = service
            failure = (
                "provider"
                if service in ("schema", "tool_limit", "context_limit", "model")
                else "infrastructure"
            )
        else:
            failure = (
                "evaluator"
                if reason in ("evaluator", "setup", "snapshot")
                else "harness"
            )
    elif status in ("timeout", "budget"):
        failure = "budget"
    elif status == "failed":
        failure = (
            "model_execution"
            if trace.counts["tool_errors"]
            or any(
                s.details.get("business_errors") or s.details.get("foreign_calls")
                for s in scores
            )
            else "incomplete"
        )
    elif status == "cancelled":
        failure = "cancelled"
    if plan.config.suite:
        trace.counts["suite_trial"] = 1
    if plan.config.suite in ("e4", "e4a"):
        from .project import diagnostics

        diagnostics(case, trace, final, profile, scores)
    if plan.config.suite == "e2" and exposure == "deferred":
        trace.counts["discovery_trial"] = 1
    if trace.public:
        trace.counts["bfcl_trial"] = 1
    if plan.config.suite in ("e3", "e3a", "e3c"):
        from .controlled import context_stats

        context_stats(trace, scores, status, plan.config.suite)
    constraints = {r.id for r in case.checks if isinstance(r, TraceRule) and r.required}
    trace.counts["violations"] = sum(
        not s.passed and s.id in constraints for s in scores
    )
    trace.counts["side_effects"] = final.get("writes", 0)
    trace.counts["duplicate_writes"] = (
        max(0, final.get("writes", 0) - 1)
        if any(
            isinstance(r, TraceRule)
            and r.tool == "reserve"
            and r.check == "executed_once"
            for r in case.checks
        )
        else 0
    )
    trace.counts["recoveries"] = sum(
        s.passed and getattr(r, "check", None) == "recovered"
        for s, r in zip(scores, case.checks)
    )
    trace.add("trial_end", status=status, reason=reason, cleanup_ok=cleanup_ok)
    path = f"traces/{trial.trial_id}.jsonl"
    with trace.timed("trace_write"), (folder / path).open("x", encoding="utf8") as f:
        for row in trace.rows:
            f.write(
                json.dumps(trace.export(row), ensure_ascii=False, allow_nan=False)
                + "\n"
            )
    effective = effective_config(exposure, config, memory, mode=plan.config.mode)
    return TrialResult(
        **trial.model_dump(),
        mode=plan.config.mode,
        failure=failure,
        stages={
            k: aggregate([r for r in trace.requests if r.get("stage") == i])
            for i, k in enumerate(("construction", "task"))
        }
        if plan.config.suite == "e4" and plan.config.mode == "live"
        else {},
        model=config.model.id,
        protocol=protocol,
        config=effective,
        counts=dict(trace.counts),
        usage=aggregate(trace.requests),
        initial=initial,
        final=final,
        trace=path,
        timings=dict(trace.timings),
        duration=perf_counter() - trace.start,
        setup_ok=setup_ok,
        cleanup_ok=cleanup_ok,
        status=status,
        reason=reason,
        scores=scores,
    )


def select_client(plan, client_factory, live):
    cfg = plan.config
    if cfg.order == "balanced" and cfg.split == "test":
        raise ValueError("Use the locked evals.benchmark entry for Test")
    if live:
        from .live import LiveClient

        if (
            cfg.mode != "live"
            or cfg.split != "dev"
            or not plan.trials
            or any(c.split != "dev" for c in plan.cases.values())
            or client_factory is not MockClient
        ):
            raise ValueError("Only Dev can run live")
        client_factory = LiveClient
    elif cfg.mode != "mock" or not issubclass(client_factory, MockClient):
        raise ValueError("Explicit live opt-in required")
    return client_factory


async def run(plan, *, client_factory=MockClient, live=False, attempt=None):
    cfg = plan.config
    client_factory = select_client(plan, client_factory, live)
    folder = Path(cfg.output_dir) / (cfg.experiment_id + "-" + uuid4().hex[:12])
    folder.mkdir(parents=True, exist_ok=False)
    (folder / "traces").mkdir()
    meta = manifest(plan)
    meta["attempt"] = attempt or "initial"
    meta["run_id"] = folder.name
    meta["actual_order"] = []
    write_json(folder / "manifest.json", meta)
    write_json(
        folder / "experiment.json",
        cfg.model_dump(exclude={"dataset", "models_file", "output_dir"}),
    )
    try:
        with (folder / "results.jsonl").open("x", encoding="utf8") as f:
            for trial in plan.trials:
                result = await execute(
                    plan, trial, folder, plan.external, client_factory
                )
                meta["actual_order"].append(result.trial_id)
                f.write(result.model_dump_json() + "\n")
                f.flush()
                os.fsync(f.fileno())
                if result.status == "cancelled":
                    raise asyncio.CancelledError
                if result.status == "infrastructure" and (
                    cfg.on_error == "stop"
                    or result.reason in ("authentication", "quota", "model")
                ):
                    break
    finally:
        meta["ended"] = now()
        write_json(folder / "manifest.json", meta)
        report(folder)
    return folder
