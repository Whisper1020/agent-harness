"""Measure public SDK operations on independent, temporary SQLite files."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from agent_harness.memory import MemoryCandidate, MemoryConfig, MemoryManager


def timing(run, count=5):
    samples = []
    for _ in range(count):
        start = perf_counter()
        result = run()
        samples.append((perf_counter() - start) * 1000)
    return result, round(median(samples), 3)


def measure(size):
    with TemporaryDirectory(prefix="harness-memory-bench-") as folder:
        path = Path(folder) / "test.db"
        cfg = MemoryConfig(enabled=True, storage_path=path)

        def open_manager():
            return MemoryManager(workspace=folder, config=cfg)

        with open_manager() as m:
            start = perf_counter()
            for i in range(0, size, 100):
                batch = [
                    MemoryCandidate(
                        memory_type="semantic",
                        subject=f"project.module.{j:06}",
                        content=f"检查文件 src/module_{j:06}.py 的 compute_result() 返回值和错误代码 E{j:06}。",
                        tags=["project", "validation"],
                    )
                    for j in range(i, i + 100)
                ]
                added = m.remember_many(batch, scope="project")
                assert all(r.action == "added" for r in added)
            elapsed = round(perf_counter() - start, 3)
            target = added[-1].record
        bytes_on_disk = path.stat().st_size

        def reopen():
            with open_manager() as client:
                return client.list_memories(limit=1)

        first, cold = timing(reopen)
        assert len(first) == 1
        with open_manager() as m:
            item, by_id = timing(lambda: m.get(target.id))
            hits, lookup = timing(lambda: m.search(f"E{size - 1:06}"))
            page, paging = timing(lambda: m.list_memories(limit=25, offset=size // 2))
            assert target == item and hits == (target,) and len(page) == 25
            change, update = timing(
                lambda: m.update(
                    target.id, {"content": "修订后的说明"}, expected_revision=1
                ),
                1,
            )
            assert change.record.revision == 2
            forgotten, delete = timing(
                lambda: m.forget(target.id, expected_revision=2), 1
            )
            assert forgotten.action == "forgotten" and not m.get(target.id)
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            assert not db.execute("PRAGMA foreign_key_check").fetchall()
            assert db.execute("SELECT count(*) FROM memories").fetchone() == (size - 1,)
        return dict(
            records=size,
            write_s=elapsed,
            db_bytes=bytes_on_disk,
            reopen_ms=cold,
            get_ms=by_id,
            search_ms=lookup,
            page_ms=paging,
            update_ms=update,
            forget_ms=delete,
        )


if __name__ == "__main__":
    for size in (100, 1000, 10000):
        print(json.dumps(measure(size)), flush=True)
