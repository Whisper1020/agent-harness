"""Session provenance, deterministic search and inactive-by-default integration."""

from pathlib import Path
from uuid import uuid4

import pytest

from agent_harness.memory import (
    MemoryAccessError,
    MemoryConfig,
    MemoryManager,
    MemorySource,
    MemoryValidationError,
)
from tests.test_agent_runtime import reply
from tests.test_memory import candidate, manager
from tests.test_session import attach


def reference(session):
    entry = session.entry_index(session.head)
    return MemorySource(
        kind="session",
        session_id=session.id,
        entry_id=entry.id,
        message_id=entry.message_id,
        run_id=entry.run_id,
    )


@pytest.mark.asyncio
async def test_session_evidence_and_fork(tmp_path):
    s, client = attach(tmp_path, [reply()])
    other = tmp_path / "other"
    other.mkdir()
    fork = None
    try:
        await s.agent.run("private history marker")
        original = s.manager
        src = reference(original)
        assert src.run_id and src.message_id != src.entry_id
        m = manager(tmp_path)
        c = candidate(sources=(src,))
        with pytest.raises(MemoryAccessError):
            m.remember(c, scope="project")
        with pytest.raises(MemoryAccessError):
            manager(tmp_path, other).remember(c, scope="project", session=original)
        for field in ("message_id", "entry_id", "run_id"):
            invalid = src.model_copy(update={field: str(uuid4())})
            with pytest.raises(MemoryValidationError):
                m.remember(
                    candidate(sources=[invalid]), scope="project", session=original
                )
        r = m.remember(c, scope="project", session=original).record
        fork = original.fork(original.head)
        child = reference(fork)
        assert (
            child.message_id == src.message_id
            and child.entry_id != src.entry_id
            and child.session_id != src.session_id
            and child.run_id is None
        )
        before = [x.log.path.read_bytes() for x in (original, fork)]
        with pytest.raises(MemoryAccessError):
            m.remember(c, scope="project", session=fork)
        merged = m.remember(candidate(sources=[child]), scope="project", session=fork)
        assert merged.action == "merged" and merged.record.sources == (src, child)
        assert m.remember(c, scope="project", session=original).action == "unchanged"
        exported = m.export_markdown()
        assert src.session_id in exported and child.entry_id in exported
        assert "private history marker" not in exported
        m.forget(r.id, expected_revision=2)
        assert before == [x.log.path.read_bytes() for x in (original, fork)]
        assert not m.list_memories()
    finally:
        if fork:
            fork.close()
        s.close()


@pytest.mark.asyncio
async def test_ordinary_run_does_not_use_storage(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))

    def fail(*a, **k):
        raise AssertionError("Unexpected SQLite access")

    monkeypatch.setattr("sqlite3.connect", fail)
    s, client = attach(tmp_path, [reply()])
    try:
        with MemoryManager(config=MemoryConfig(enabled=True), workspace=tmp_path):
            result = await s.agent.run("请记住这段信息。")
        assert (
            result.completed
            and result.model_call_count == 1
            and len(client.contexts) == 1
        )
        ctx = client.contexts[0]
        assert [t.name for t in ctx.tools] == ["multiply"]
        assert [m.role for m in ctx.messages] == ["user"]
        assert [m.role for m in s.manager.active_history()] == ["user", "assistant"]
        assert not (tmp_path / ".agent-harness" / "memory").exists()
    finally:
        s.close()


def test_rank_scope_and_filters(tmp_path):
    m = manager(tmp_path)
    rows = m.remember_many(
        [
            candidate(subject="P134", content="中文 中文流程"),
            candidate(
                subject="project", content="English issues", tags=["P134", "tools"]
            ),
            candidate(
                subject="mixed",
                content=r"中文 code P134: do_work() D:\Repo\test.py -32001",
                memory_type="episodic",
            ),
            candidate(
                subject="长正文",
                content="a" * 15000 + "定位结尾",
                memory_type="procedural",
            ),
        ],
        scope="project",
    )
    a, b, c, d = [v.record for v in rows]
    assert m.search("p134") == (a, b, c)
    assert m.search("English", tag="tools") == (b,)
    assert m.search("中文 do_work")[0] == c
    assert (
        m.search("do_work()")
        == m.search(r"D:\Repo\test.py")
        == m.search("-32001")
        == (c,)
    )
    assert m.search("定位结尾") == (d,)
    assert m.search("P134", limit=2) == (a, b)
    assert m.list_memories(memory_type="procedural") == (d,)
    assert m.list_memories(subject=a.subject) == (a,)
    assert m.list_memories(tag="P134", scope="project") == (b,)
    assert m.search("中文", scope="user") == ()
    assert not m.search("不存在")
    assert not m.search("%") and not m.list_memories(subject="' OR 1=1 --")
    assert not m.search("' OR 1=1 --", tag="nonexistent")
    assert m.search("p134") == manager(tmp_path).search("p134")
    assert len(m.list_memories()) == 4
    for args in [
        dict(limit=True),
        dict(limit=0),
        dict(limit=201),
        dict(offset=-1),
        dict(status=None),
        dict(tag=""),
        dict(memory_type="bad"),
        dict(scope="unknown"),
    ]:
        with pytest.raises(MemoryValidationError):
            m.list_memories(**args)
    with pytest.raises(MemoryValidationError):
        m.search("  ")


def test_pagination(tmp_path):
    m = manager(tmp_path)
    values = [candidate(subject=f"note.{i}", content="common") for i in range(80)]
    m.remember_many(values, scope="user")
    a = m.list_memories()
    b = m.list_memories(offset=50)
    assert len(a) == 50 and len(b) == 30
    assert a + b == m.list_memories(limit=80) and len(m.search("common")) == 10
    assert not m.list_memories(offset=100)
    assert len(m.export_markdown().split("## user")) == 81
    with pytest.raises(MemoryValidationError):
        m.remember_many(values * 2, scope="user")


def test_markdown_snapshot(tmp_path):
    m = manager(tmp_path)
    c = candidate(
        subject="<script> [name] *",
        tags=["a_b"],
        content="文档\n```\n# Title\n![](http://invalid)",
    )
    r = m.remember(c, scope="user").record
    m.pin(r.id, expected_revision=1)
    m.remember(candidate(content="项目", memory_type="episodic"), scope="project")
    view = m.export_markdown(scope="user")
    assert view == manager(tmp_path).export_markdown(scope="user")
    assert c.content in view and "项目" not in view and "<script>" not in view
    assert (
        "````text" in view
        and "Revision: 2" in view
        and "Pinned: true" in view
        and "Source: sdk" in view
    )
    assert "episodic" in m.export_markdown(scope="project")
    assert not (tmp_path / "AGENTS.md").exists()
    assert set(tmp_path.iterdir()) == {tmp_path / "memory.db"}
