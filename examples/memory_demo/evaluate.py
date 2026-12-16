"""Fixed labeled queries and local request-preparation costs. No model calls."""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from agent_harness.agent.management import estimate
from agent_harness.core.messages import TextBlock, UserMessage
from agent_harness.llm.types import ContextPolicy, ModelConfig, ModelContext
from agent_harness.memory import MemoryCandidate, MemoryConfig, MemoryManager
from agent_harness.memory.context import RunMemory, select, task_query

from .benchmark import timing


def candidate(title, text):
    return MemoryCandidate(subject=title, content=text, memory_type="semantic")


def message(text):
    return UserMessage(content=[TextBlock(text=text)])


def quality():
    with TemporaryDirectory() as folder:
        p = Path(folder)
        cfg = MemoryConfig(enabled=True, storage_path=p / "quality.db")
        b = p / "B"
        b.mkdir()
        with MemoryManager(workspace=b, config=cfg) as other:
            other.remember(candidate("deployment", "foreign project"), scope="project")
        labels = {
            "tool_exposure.default": "Direct by default",
            "部署代号": "北风",
            "deployment": "Deployment code is ASPEN",
            "cache": "Retry cache_flush() on E219",
            "docs": "使用中文说明 SQLite",
            "stat": "Failure at src/status.py",
            "unrelated": "Use cold water",
        }
        samples = [
            (["tool_exposure.default"], ["tool_exposure.default"]),
            (["请问这个项目的部署代号是什么？"], ["部署代号"]),
            (["What is our deployment code?"], ["deployment"]),
            (["请说明 SQLite"], ["docs"]),
            (["部署代号", "继续"], ["部署代号"]),
            (["cache_flush() E219"], ["cache"]),
            (["src/status.py"], ["stat"]),
            (["bicycle repair"], []),
            (["foreign project"], []),
            (["yesterday"], []),
            (["发布暗号"], ["部署代号"]),
            (["statistical analysis"], []),
            (["How to fix a cache failure?"], ["cache"]),
        ]
        tp = fp = fn = 0
        cases = []
        with MemoryManager(workspace=p, config=cfg) as m:
            m.remember_many(
                [candidate(k, v) for k, v in labels.items()], scope="project"
            )
            r = m.remember(candidate("legacy", "yesterday"), scope="project").record
            m.archive(r.id, expected_revision=1)
            for prompts, expected in samples:
                query = task_query([message(t) for t in prompts])
                hits = {r.subject for r in select(m, "quality", query).retrieved}
                tp += len(hits.intersection(expected))
                fp += len(hits.difference(expected))
                fn += len(set(expected) - hits)
                cases.append([prompts, query, sorted(hits), expected])
        return dict(
            cases=cases,
            correct=tp,
            extra=fp,
            missed=fn,
            precision=tp / (tp + fp),
            recall=tp / (tp + fn),
        )


async def measure(n):
    from statistics import median
    from types import SimpleNamespace

    with TemporaryDirectory() as folder:
        cfg = MemoryConfig(enabled=True, storage_path=Path(folder) / "bench.db")
        with MemoryManager(workspace=folder, config=cfg) as m:
            for i in range(0, n, 100):
                rows = m.remember_many(
                    [
                        candidate(
                            f"module.{j:06}",
                            f"检查 src/module_{j:06}.py 返回的错误代码 E{j:06}",
                        )
                        for j in range(i, i + 100)
                    ],
                    scope="project",
                )
            m.pin(rows[0].record.id, expected_revision=1)
            prompt = message(f"E{n - 1:06}")
            _, core = timing(lambda: m.list_memories(pinned=True, limit=65))
            _, auto = timing(lambda: m.search(prompt.content[0].text, pinned=False))
            record = SimpleNamespace(run_id="sample", task_instructions=[prompt])
            ctx = SimpleNamespace(messages=[prompt], run_messages=[prompt])
            model = ModelConfig(id="sample", provider="local")

            def cost(c):
                return estimate(c, model, None, ContextPolicy())

            first = []
            later = []
            for _ in range(5):
                run = RunMemory(m, "sample")
                for times in (first, later):
                    view = ModelContext(messages=[prompt])
                    start = perf_counter()
                    await run.apply(view, ctx, record, cost, (), False)
                    times.append((perf_counter() - start) * 1000)
            snap = run.snapshot
            ids = [r.id for r in snap.core + snap.retrieved]
            valid, check = timing(lambda: m.valid_revisions(ids))
            assert len(ids) == len(valid) == 2
            return dict(
                n=n,
                core_ms=core,
                search_ms=auto,
                check_ms=check,
                first_ms=round(median(first), 3),
                later_ms=round(median(later), 3),
                selected=len(ids),
                estimated=snap.estimated_tokens,
            )


if __name__ == "__main__":
    print(json.dumps(quality(), ensure_ascii=False))
    for size in (100, 1000, 10000):
        print(json.dumps(asyncio.run(measure(size))), flush=True)
