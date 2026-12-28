"""One writer per run. Immutable attempt commits, replaceable derived projections."""

import asyncio
import json
import os
import random
import shutil
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from .analysis import inspect_trace
from .bfcl import ROOT, digest, fingerprint
from .collector import aggregate
from .formal import hashes
from .mock import MockClient
from .reporting import manifest, now, report, write_json
from .runner import execute, select_client
from .schemas import TrialResult

TRANSIENT = {"transport", "timeout", "stream_interrupted", "rate", "upstream"}
STOP = {
    "authentication",
    "configuration",
    "quota",
    "model",
    "endpoint",
    "schema",
    "tool_limit",
    "context_limit",
}
LIMIT = 3


@contextmanager
def lock(folder):
    with (folder / "writer.lock").open("a+b") as stream:
        stream.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def read(path):
    return json.loads(path.read_text("utf8"))


def identity(meta):
    return fingerprint(
        {
            k: v
            for k, v in meta.items()
            if k
            not in (
                "started",
                "ended",
                "run_id",
                "actual_order",
                "dirty",
                "commit",
                "identity",
            )
        }
    )


def events(path):
    if path.exists():
        with path.open("rb") as stream:
            for line in stream:
                if line.endswith(b"\n"):
                    yield json.loads(line)


def partial(work):
    records = {}
    http = 0
    for row in events(work / "journal.jsonl"):
        if row["event"] == "request":
            records[row["request"]] = dict(row, usage={})
        elif row["event"] == "request_end":
            records[row["request"]] = row
        elif row["event"] == "http_attempt":
            http += 1
    return aggregate(list(records.values()))["all"], http


def finish(work, start, result):
    number = start["number"]
    interrupted = result is None or result.status == "cancelled"
    valid = result is not None and result.valid
    if result is None:
        usage, http = partial(work)
        kind = stage = "interrupted"
        service = {}
    else:
        path = work / result.trace
        start = dict(start, trace_sha256=digest(path.read_bytes()))
        usage = result.usage["all"]
        http = result.counts["http_requests"]
        service = next(
            (
                e
                for e in reversed(list(events(path)))
                if e["event"] == "service_failure" and e["kind"] == result.reason
            ),
            {},
        )
        kind = service.get("kind") or result.failure
        stage = service.get("phase") or (
            result.reason
            if result.status == "infrastructure"
            else "grading"
            if result.reason == "grading"
            else "runtime"
        )
    # Only isolated fixtures can restart. A budget/tool timeout is never a transport timeout.
    retry = number < LIMIT and (
        interrupted or (not valid and service.get("kind") in TRANSIENT)
    )
    state = (
        ("completed_success" if result.success else "completed_failure")
        if valid
        else ("interrupted" if interrupted else "retryable_invalid")
        if retry
        else "final_invalid"
    )
    delay = (
        max(service.get("retry_after", 0), 6 * 2 ** (number - 1) + random.uniform(0, 4))
        if retry and not interrupted
        else 0
    )
    row = dict(
        **start,
        ended=now(),
        state=state,
        kind=kind,
        phase=stage,
        valid=valid,
        retry=retry,
        delay=delay,
        http=http,
        usage=usage,
        complete=usage["requests"] == usage["complete"] and result is not None,
        result=result.model_dump() if result else None,
    )
    row["record_sha256"] = fingerprint(row)
    write_json(work / "commit.json", row)
    return row


def history(folder, trial, *, recover=False):
    rows = []
    for number in range(1, LIMIT + 1):
        work = folder / "attempts" / f"{trial}-{number}"
        if not (work / "start.json").exists():
            if (
                (work / "commit.json").exists()
                or (work / "journal.jsonl").exists()
                or any(
                    (folder / "attempts" / f"{trial}-{j}").exists()
                    for j in range(number + 1, LIMIT + 1)
                )
            ):
                raise ValueError("Missing attempt start")
            break
        start = read(work / "start.json")
        if (work / "commit.json").exists():
            row = read(work / "commit.json")
            if "record_sha256" in row and row["record_sha256"] != fingerprint(
                {k: v for k, v in row.items() if k != "record_sha256"}
            ):
                raise ValueError("Damaged attempt record")
            if any(row.get(k) != v for k, v in start.items()):
                raise ValueError("Attempt mismatch")
            if row["result"]:
                result = TrialResult.model_validate(row["result"])
                inspect_trace(result, list(events(work / result.trace)))
                if (
                    row["usage"] != result.usage["all"]
                    or row["valid"] != result.valid
                    or row["http"] != result.counts["http_requests"]
                    or result.trial_id != trial
                    or digest((work / result.trace).read_bytes()) != row["trace_sha256"]
                ):
                    raise ValueError("Invalid trace")
        elif recover:
            row = finish(work, start, None)
        else:
            row = dict(**start, state="running", retry=False, valid=False, result=None)
        rows.append(row)
        if not row["retry"]:
            break
    return rows


def status(folder):
    folder = Path(folder)
    counts = Counter()
    for t in read(folder / "manifest.json")["trials"]:
        rows = history(folder, t["trial_id"])
        counts[rows[-1]["state"] if rows else "pending"] += 1
    return dict(counts)


def totals(rows):
    data = dict(
        attempts=len(rows),
        http=sum(r["http"] for r in rows),
        unknown_attempts=sum(not r["complete"] for r in rows),
    )
    for key in ("requests", "complete", "known_input_tokens", "known_output_tokens"):
        values = [r["usage"][key] for r in rows if r["usage"][key] is not None]
        data[key] = sum(values) if values or not rows else None
    return data


def project(folder, meta):
    if meta["identity"] != identity(meta):
        raise ValueError("Changed experiment identity")
    ledger = []
    results = []
    order = []
    valid = []
    trials = {}
    for t in meta["trials"]:
        tid = t["trial_id"]
        rows = history(folder, tid)
        if not rows:
            trials[tid] = dict(state="pending", selected=None)
            continue
        last = rows[-1]
        if last["state"] == "running":
            raise ValueError("Resume interrupted run first")
        final = not last["retry"]
        trials[tid] = dict(
            state=last["state"], selected=last["attempt_id"] if final else None
        )
        ledger.extend({k: v for k, v in row.items() if k != "result"} for row in rows)
        if last["valid"]:
            valid.append(last)
        if final and last["result"]:
            t = TrialResult.model_validate(last["result"])
            source = folder / "attempts" / f"{tid}-{last['number']}" / t.trace
            shutil.copyfile(source, folder / t.trace)
            results.append(t.model_dump_json() + "\n")
            order.append(tid)
    tmp = folder / "results.tmp"
    tmp.write_text("".join(results), encoding="utf8", newline="\n")
    tmp.replace(folder / "results.jsonl")
    meta.update(
        actual_order=order,
        ended=meta.get("ended")
        if meta.get("ended") and meta.get("actual_order") == order
        else now(),
    )
    write_json(folder / "manifest.json", meta)
    write_json(
        folder / "reliability.json",
        dict(
            trials=trials,
            attempts=ledger,
            all_attempts=totals(ledger),
            selected_valid=totals(valid),
            first_valid=sum(a["number"] == 1 and a["valid"] for a in ledger),
            retries=sum(a["number"] > 1 for a in ledger),
        ),
    )
    return report(folder)


def rebuild(folder):
    folder = Path(folder)
    with lock(folder):
        return project(folder, read(folder / "manifest.json"))


async def run(
    plan, *, live=False, resume=None, client_factory=MockClient, sleep=asyncio.sleep
):
    factory = select_client(plan, client_factory, live)
    return await _execute_plan(plan, factory, resume, sleep)


async def _execute_plan(plan, factory, resume, sleep, *, formal_test=False):
    consecutive = 0
    cfg = plan.config
    from .environment import ENVIRONMENTS
    from .public import grade

    if (plan.external and plan.external != {"bfcl": grade}) or any(
        not ENVIRONMENTS[c.environment_id].__module__.startswith("evals.")
        or c.environment_id
        not in {"bfcl", "inventory", "fault", "project", "ledger", "release"}
        for c in plan.cases.values()
    ):
        raise ValueError("Recovery requires isolated built-in fixtures")
    meta = manifest(plan)
    meta["attempt"] = "reliable"
    meta["cases_sha256"] = fingerprint(
        {k: c.model_dump(mode="json") for k, c in plan.cases.items()}
    )
    meta["source"] = fingerprint(
        hashes([*(ROOT / "src").rglob("*.py"), ROOT / "pyproject.toml"])
    )
    meta["identity"] = identity(meta)
    if resume is not None and (
        Path(resume).name != resume or not resume.startswith(cfg.experiment_id + "-")
    ):
        raise ValueError("Expected run id")
    folder = Path(cfg.output_dir) / (
        resume or cfg.experiment_id + "-" + uuid4().hex[:12]
    )
    if resume is None:
        folder.mkdir(parents=True, exist_ok=False)
        (folder / "traces").mkdir()
        meta.update(run_id=folder.name, actual_order=[])
        write_json(folder / "manifest.json", meta)
        write_json(folder / "experiment.json", meta["configuration"])
    with lock(folder):
        prior = read(folder / "manifest.json")
        if (
            prior["run_id"] != folder.name
            or prior["identity"] != identity(prior)
            or prior["identity"] != meta["identity"]
        ):
            raise ValueError("Changed experiment identity")
        if read(folder / "experiment.json") != prior["configuration"]:
            raise ValueError("Changed experiment configuration")
        # Verify all existing attempts before starting any new paid work.
        if resume:
            status(folder)
        print("Run", folder.name, flush=True)
        try:
            for t in plan.trials:
                rows = history(folder, t.trial_id, recover=True)
                while not rows or rows[-1]["retry"]:
                    if rows:
                        left = (
                            rows[-1]["delay"]
                            - (
                                datetime.fromisoformat(now())
                                - datetime.fromisoformat(rows[-1]["ended"])
                            ).total_seconds()
                        )
                        if left > 0:
                            await sleep(left)
                    number = len(rows) + 1
                    work = folder / "attempts" / f"{t.trial_id}-{number}"
                    (work / "traces").mkdir(parents=True, exist_ok=True)
                    start = dict(
                        trial_id=t.trial_id,
                        case=t.case_id,
                        profile=t.profile,
                        repetition=t.repetition,
                        number=number,
                        attempt_id=uuid4().hex,
                        started=now(),
                        retry_reason=rows[-1]["kind"] if rows else None,
                    )
                    write_json(work / "start.json", start)
                    with (work / "journal.jsonl").open("x", encoding="utf8") as stream:

                        def journal(row):
                            stream.write(json.dumps(row, ensure_ascii=False) + "\n")
                            stream.flush()
                            if row["event"] in ("http_attempt", "request_end"):
                                os.fsync(stream.fileno())

                        result = await execute(
                            plan, t, work, plan.external, factory, journal=journal
                        )
                    row = finish(work, start, result)
                    rows.append(row)
                    print(
                        t.case_id,
                        t.profile,
                        t.repetition,
                        number,
                        row["state"],
                        row["kind"],
                        flush=True,
                    )
                    if formal_test:
                        consecutive = consecutive + 1 if row["kind"] in TRANSIENT else 0
                        if consecutive >= 3:
                            print("Transport pause 60s", flush=True)
                            await sleep(60)
                            consecutive = 0
                        if row["kind"] in {"harness", "evaluator"}:
                            raise RuntimeError("Formal trial needs evidence review")
                    if result.status == "cancelled":
                        raise asyncio.CancelledError
                    if row["kind"] in STOP or (
                        not row["retry"] and not row["valid"] and cfg.on_error == "stop"
                    ):
                        return folder
        finally:
            if not status(folder).get("running"):
                project(folder, prior)
    return folder
