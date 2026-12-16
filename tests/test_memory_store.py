"""Real SQLite, separate processes and injected transaction failures."""

import sqlite3
import subprocess
import sys
import time
from contextlib import closing

import pytest

from agent_harness.memory import (
    MemoryAccessError,
    MemoryBusy,
    MemoryNotFound,
    MemorySource,
    MemoryStoreError,
)
from tests.test_memory import candidate, manager


def db(tmp):
    return closing(sqlite3.connect(tmp / "memory.db", isolation_level=None))


def test_version_reopen_and_removal(tmp_path):
    m = manager(tmp_path)
    r = m.remember(candidate(), scope="user").record
    m.close()
    m.close()
    with pytest.raises(MemoryAccessError):
        m.list_memories()
    assert manager(tmp_path).get(r.id) == r
    with db(tmp_path) as d:
        assert d.execute("PRAGMA user_version").fetchone() == (1,)
        d.execute("PRAGMA user_version=42")
    with pytest.raises(MemoryStoreError, match="version"):
        manager(tmp_path).get(r.id)
    with db(tmp_path) as d:
        assert d.execute("PRAGMA user_version").fetchone() == (42,)
        assert d.execute("SELECT count(*) FROM memories").fetchone() == (1,)


@pytest.mark.parametrize(
    "schema", ["version_zero", "missing", "corrupt", "cannot_open", "gone"]
)
def test_db_damage(tmp_path, schema):
    p = tmp_path / "memory.db"
    m = manager(tmp_path)
    if schema == "corrupt":
        p.write_bytes(b"unreadable data")
    elif schema == "cannot_open":
        p.mkdir()
    elif schema == "gone":
        m.list_memories()
        p.unlink()
    else:
        with db(tmp_path) as d:
            d.execute("CREATE TABLE unrelated(value)")
            if schema == "missing":
                d.execute("PRAGMA user_version=1")
    before = p.read_bytes() if p.is_file() else None
    with pytest.raises(MemoryStoreError):
        m.remember(candidate(), scope="user")
    assert not p.is_file() if before is None else before == p.read_bytes()


def test_malformed_tags(tmp_path):
    m = manager(tmp_path)
    r = m.remember(candidate(), scope="project").record
    with db(tmp_path) as d:
        d.execute("UPDATE memories SET tags='invalid private data'")
    for op in (lambda: m.search("Direct"), lambda: m.get(r.id), m.export_markdown):
        with pytest.raises(MemoryStoreError) as error:
            op()
        assert "private" not in str(error.value)


def test_storage_paths(tmp_path, monkeypatch):
    from pathlib import Path

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    sessions = tmp_path / ".agent-harness" / "sessions"
    sessions.mkdir(parents=True)
    with pytest.raises(MemoryStoreError):
        manager(sessions).list_memories()
    assert not list(sessions.iterdir())
    target = tmp_path / "other.db"
    target.write_bytes(b"unrelated")
    (tmp_path / "memory.db").hardlink_to(target)
    with pytest.raises(MemoryStoreError):
        manager(tmp_path).list_memories()
    assert target.read_bytes() == b"unrelated"


def test_conflict_lookup_is_bounded(tmp_path, monkeypatch):
    # Count VM work, without making a machine-dependent timing assertion.
    m = manager(tmp_path)
    for i in range(0, 600, 100):
        m.remember_many(
            [candidate(subject=f"subject-{j}") for j in range(i, i + 100)], scope="user"
        )
    original = sqlite3.connect

    def counted(*args, **kwargs):
        conn = original(*args, **kwargs)
        conn.set_progress_handler(lambda: 1, 3000)
        return conn

    monkeypatch.setattr(sqlite3, "connect", counted)
    assert (
        m.remember(candidate(content="other", subject="subject-0"), scope="user").action
        == "conflict"
    )
    assert m.remember(candidate(), scope="user").action == "added"


def test_read_only(tmp_path):
    m = manager(tmp_path)
    r = m.remember(candidate(), scope="user").record
    p = tmp_path / "memory.db"
    mode = p.stat().st_mode
    try:
        p.chmod(0o400)
        with pytest.raises(MemoryStoreError):
            m.forget(r.id, expected_revision=1)
    finally:
        p.chmod(mode)
    assert m.get(r.id) == r


@pytest.mark.parametrize(
    "table,operation",
    [
        ("memory_sources", "add"),
        ("memory_changes", "update"),
        ("memory_tombstones", "forget"),
    ],
)
def test_rollback(tmp_path, monkeypatch, table, operation):
    m = manager(tmp_path)
    r = m.remember(candidate(), scope="user").record
    connect = sqlite3.connect

    def failing(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.execute(f"""CREATE TEMP TRIGGER failed BEFORE INSERT ON main.{table}
            BEGIN SELECT RAISE(ABORT,'private error'); END""")
        return conn

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", failing)
        with pytest.raises(MemoryStoreError) as error:
            if operation == "add":
                m.remember(candidate(subject="another"), scope="user")
            if operation == "update":
                m.update(r.id, {"content": "updated"}, expected_revision=1)
            if operation == "forget":
                m.forget(r.id, expected_revision=1)
        assert "private" not in str(error.value)
    assert m.list_memories() == (r,)
    with db(tmp_path) as d:
        assert d.execute("SELECT count(*) FROM memory_changes").fetchone() == (1,)
        assert d.execute("SELECT count(*) FROM memory_sources").fetchone() == (1,)
        assert d.execute("SELECT count(*) FROM memory_tombstones").fetchone() == (0,)


@pytest.mark.parametrize("lock", ["BEGIN IMMEDIATE", "BEGIN"])
def test_busy_and_real_commit_failure(tmp_path, lock):
    m = manager(tmp_path, busy_timeout_ms=65)
    r = m.remember(candidate(), scope="user").record
    with db(tmp_path) as held:
        held.execute(lock)
        held.execute("SELECT * FROM memories").fetchone()
        start = time.monotonic()
        with pytest.raises(MemoryBusy):
            m.pin(r.id, expected_revision=1)
        assert time.monotonic() - start < 3
    assert m.get(r.id) == r
    assert m.pin(r.id, expected_revision=1).record.revision == 2


def test_forget_tombstones(tmp_path):
    m = manager(tmp_path)
    c = candidate(content="forget-this-value", tags=["old_label"])
    r = m.remember(c, scope="project").record
    m.pin(r.id, expected_revision=1)
    m.remember(
        c.model_copy(update={"sources": (MemorySource(kind="user"),)}), scope="project"
    )
    with db(tmp_path) as d:
        assert d.execute(
            "SELECT operation,old_revision,new_revision FROM memory_changes ORDER BY new_revision"
        ).fetchall() == [("added", 0, 1), ("updated", 1, 2), ("merged", 2, 3)]
    assert m.forget(r.id, expected_revision=3).action == "forgotten"
    with pytest.raises(MemoryNotFound):
        m.forget(r.id, expected_revision=3)
    assert not m.get(r.id, include_inactive=True)
    assert not m.search("forget") and c.content not in m.export_markdown()
    with db(tmp_path) as d:
        for table in ["memories", "memory_sources", "memory_changes"]:
            assert d.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)
        tomb = d.execute("SELECT * FROM memory_tombstones").fetchone()
        assert len(tomb) == 3 and all(
            v not in str(tomb) for v in [str(r.id), c.subject, c.content, c.tags[0]]
        )
    m = manager(tmp_path)
    duplicate = candidate(content="\nforget-this-value ")
    assert m.remember(duplicate, scope="project").action == "blocked"
    assert m.remember(duplicate, scope="user").action == "added"
    other = m.remember(candidate(), scope="project").record
    assert (
        m.update(other.id, {"content": c.content}, expected_revision=1).action
        == "blocked"
    )
    assert m.remember_again(c, scope="project").action == "conflict"
    m.archive(other.id, expected_revision=1)
    assert m.remember(c, scope="project").action == "blocked"
    fresh = m.remember_again(c, scope="project")
    assert (
        fresh.action == "added"
        and fresh.record.id != r.id
        and fresh.record.revision == 1
    )


CHILD = """
from pathlib import Path
import sys,time
from agent_harness.memory import MemoryConfig,MemoryCandidate,MemoryManager,RevisionConflict
p=Path(sys.argv[1])
cfg=MemoryConfig(enabled=True,storage_path=p/"memory.db",busy_timeout_ms=5000)
m=MemoryManager(config=cfg,workspace=p)
c=MemoryCandidate(subject="same",content="value",memory_type="semantic")
print("ready",flush=True)
sys.stdin.readline()
try:
 if len(sys.argv)==2:
    print(m.remember(c,scope="project").action)
 else:
    print(m.pin(sys.argv[2],expected_revision=1).action)
except RevisionConflict:
 print("stale")
"""


def test_two_processes(tmp_path):
    def race(*args):
        processes = [
            subprocess.Popen(
                [sys.executable, "-X", "utf8", "-c", CHILD, str(tmp_path), *args],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
            )
            for _ in range(2)
        ]
        try:
            for proc in processes:
                assert proc.stdout.readline().strip() == "ready"
            for proc in processes:
                proc.stdin.write("go\n")
                proc.stdin.flush()
            out = sorted(proc.communicate(timeout=20)[0].strip() for proc in processes)
            assert all(proc.returncode == 0 for proc in processes)
            return out
        finally:
            for proc in processes:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()

    assert race() == ["added", "unchanged"]
    m = manager(tmp_path)
    (r,) = m.list_memories()
    assert race(str(r.id)) == ["stale", "updated"]
    assert m.get(r.id).revision == 2
