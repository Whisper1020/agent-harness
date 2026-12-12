import json
import os
import weakref

import pytest

from agent_harness.core.messages import (
    ProviderMessageData,
    SystemMessage,
    TextBlock,
    ToolResultMessage,
)
from agent_harness.session import AgentSession, SessionError, SessionManager
from agent_harness.session.index import BranchIndex, EntryIndex
from agent_harness.session.storage import Log
from tests.test_agent_runtime import batch, call, reply
from tests.test_context_management import fixture_agent, seed
from tests.test_effective_history import user
from tests.test_session import MODEL, attach


def test_byte_ranges_crlf_deferred_and_isolation(tmp_path):
    m = SessionManager(tmp_path, tmp_path, deferred=True)
    m.model("unit", MODEL)
    model = m.head
    assert m.get_entry(model).alias == "unit" and not m.log.path.exists()
    msg = user("中英 mixed\n第二行 🙂" * 10000)
    m.commit(msg)
    leaf = m.head
    assert m.get_entry(model).alias == "unit"
    m.commit(reply())
    sid, path = m.id, m.log.path
    expected = m.branch(m.head)
    m.close()
    path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    m = SessionManager(tmp_path, tmp_path, session_id=sid)
    try:
        assert (
            m.branch(m.head) == expected
            and list(m.iter_branch(m.head, 1, 2)) == expected[1:2]
        )
        data = path.read_bytes()
        for i in m.iter_index():
            loc = i.location
            raw = data[loc.offset : loc.offset + loc.length]
            assert raw.endswith(b"\r\n") and json.loads(raw)["id"] == i.id
        m.nodes[leaf].message.content.clear()
        m.get_message(msg.id).content.clear()
        assert m.get_message(msg.id) == msg
        assert m.get_entry(model).alias == "unit"
        m.commit(user("after backward seek"))
        assert m.active_history()[-1].content[0].text == "after backward seek"
    finally:
        m.close()
    assert m.log.file.closed and m.log.lock.closed
    with pytest.raises(SessionError):
        m.get_entry(leaf)


@pytest.mark.asyncio
async def test_scanning_drops_bodies_and_projection_reads_only_live_entries(
    tmp_path, monkeypatch
):
    a, c, _ = fixture_agent()
    m = SessionManager(tmp_path / "home", tmp_path)
    s = AgentSession(a, m, lambda _: MODEL, "unit")
    seed(a)
    old = m.head
    first = await a.compact()
    seed(a)
    latest = await a.compact()
    leaf = m.head
    original = a.active_history()
    expected = a.state.messages
    s.close()
    scanned = []
    reads = []
    apply = SessionManager._apply
    read = Log.read

    def track(self, record, **kwargs):
        if record.type in ("message", "compaction"):
            scanned.append(
                weakref.ref(record.message if record.type == "message" else record.data)
            )
        return apply(self, record, **kwargs)

    def count(self, location):
        reads.append(location)
        return read(self, location)

    monkeypatch.setattr(SessionManager, "_apply", track)
    monkeypatch.setattr(Log, "read", count)
    m = SessionManager(tmp_path / "home", tmp_path, session_id=m.id)
    try:
        assert len(scanned) == 6 and all(ref() is None for ref in scanned) and not reads
        assert all(isinstance(i, EntryIndex) for i in m.iter_index())
        a, c, summaries = fixture_agent([reply()])
        s = AgentSession(a, m, lambda _: MODEL, "unit")
        assert len(reads) == 3 and a.state.messages == expected and not summaries
        assert a.last_compaction.previous_id == first.id
        reads.clear()
        assert "compaction" in s.command("/tree", "") and not reads
        assert (await a.run("next")).completed and not reads
        seed(a)
        await a.compact()
        assert not reads
        s.command("/tree", old)
        assert a.state.messages == original[:2] and not a.last_compaction
        reads.clear()
        s.command("/tree", leaf)
        assert (
            len(reads) == 3
            and a.last_compaction == latest
            and a.active_history() == original
        )
    finally:
        m.close()


@pytest.mark.asyncio
async def test_compacted_recovery_keeps_original_position_and_call_ids(
    tmp_path, monkeypatch
):
    a, c, _ = fixture_agent()
    m = SessionManager(tmp_path / "home", tmp_path)
    s = AgentSession(a, m, lambda _: MODEL, "unit")
    seed(a)
    seed(a)
    m_id = m.id
    await a.compact()
    s._writer.start("run")
    s._writer.commit(user("continue"), "run", 1)
    s._writer.commit(batch(call("one"), call("two")), "run", 1)
    s._writer.tool_start("run", 1, "one")
    s.close()
    s, c = attach(tmp_path, [batch(call("one"))], sid=m_id)
    try:
        a = s.agent
        assert a.state.interrupted_batch.assistant_index == 5
        monkeypatch.setattr(
            s.manager, "active_history", lambda: pytest.fail("full read")
        )
        a.recover_interrupted_run(acknowledge_uncertain_execution=True)
        assert [x.details["error_code"] for x in a.state.messages[-2:]] == [
            "execution_unknown",
            "not_executed",
        ]
        assert (await a.run("again")).stop_reason == "protocol_error"
        assert a._history.length == s.manager.history_length
    finally:
        s.close()


@pytest.mark.asyncio
async def test_fork_streams_and_preserves_hidden_provider_and_tool_data(
    tmp_path, monkeypatch
):
    m = SessionManager(tmp_path, tmp_path)
    m.model("unit", MODEL)
    assistant = batch(call("history"))
    assistant.provider_data = ProviderMessageData(
        provider="p",
        protocol="openai-responses",
        model="m",
        endpoint="local",
        prefix_digest="d",
        items=[{"encrypted_content": "opaque" * 2000}],
    )
    result = ToolResultMessage(
        tool_call_id="history",
        tool_name="multiply",
        content=[TextBlock(text="tool" * 2000)],
    )
    m.commit(assistant)
    m.commit(result)
    m.commit(reply())
    a, c, _ = fixture_agent()
    s = AgentSession(a, m, lambda _: MODEL, "unit")
    try:
        await a.compact()
        seed(a)
        await a.compact()
        monkeypatch.setattr(m, "branch", lambda *_: pytest.fail("full branch"))
        s.command("/fork", m.head)
        assert s.manager.get_message(assistant.id) == assistant
        assert a.active_history()[:2] == [assistant, result]
        assert a._history.used_call_ids == {"history"}
        assert {i.id for i in m.iter_index()}.isdisjoint(s.manager.nodes)
    finally:
        s.close()


@pytest.mark.parametrize("kind", ["short", "changed"])
def test_random_read_rejects_corruption(tmp_path, kind):
    m = SessionManager(tmp_path, tmp_path)
    try:
        m.commit(user("payload"))
        path = m.log.path
        raw = path.read_bytes()
        path.write_bytes(
            raw[:-2] if kind == "short" else raw.replace(b"payload", b"corrupt")
        )
        with pytest.raises(SessionError, match="unreadable"):
            m.get_entry(m.head)
        assert m.log.frozen
        with pytest.raises(SessionError):
            m.commit(reply())
    finally:
        m.close()


@pytest.mark.parametrize("uncertain", [True, False])
def test_index_published_only_after_sync(tmp_path, monkeypatch, uncertain):
    m = SessionManager(tmp_path, tmp_path)
    m.commit(user("first"))
    head = m.head
    msg = reply()

    def fail(*args):
        raise OSError("disk error")

    with monkeypatch.context() as patch:
        if uncertain:
            patch.setattr(os, "fsync", fail)
        else:
            patch.setattr(m.log, "append", fail)
        with pytest.raises((SessionError, OSError)):
            m.commit(msg)
        assert (
            m.log.frozen
            and m.head == head
            and msg.id not in m.message_ids
            and m.entry_count == 1
        )
    m.close()
    reopened = SessionManager(tmp_path, tmp_path, session_id=m.id)
    try:
        assert (msg.id in reopened.message_ids) == uncertain
    finally:
        reopened.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["previous_id", "retained", "legacy", "identity"])
async def test_checkpoint_validation_during_scan(tmp_path, field):
    a, c, _ = fixture_agent()
    m = SessionManager(tmp_path, tmp_path)
    s = AgentSession(a, m, lambda _: MODEL, "unit")
    seed(a)
    await a.compact()
    seed(a)
    await a.compact()
    expected = a.state.messages
    s.close()
    path = m.log.path
    lines = path.read_bytes().splitlines()
    entry = json.loads(lines[-1])
    if field == "legacy":
        del entry["data"]["previous_id"]
    elif field == "identity":
        del entry["data"]["id"]
    else:
        entry["data"][field] = "foreign" if field == "previous_id" else ["foreign"]
    lines[-1] = json.dumps(entry).encode()
    raw = b"\n".join(lines) + b"\n"
    path.write_bytes(raw)
    if field == "legacy":
        restored = SessionManager(tmp_path, tmp_path, session_id=m.id)
        try:
            assert restored.effective_projection(restored.head)[0] == expected
        finally:
            restored.close()
    else:
        with pytest.raises(SessionError):
            SessionManager(tmp_path, tmp_path, session_id=m.id)
        assert path.read_bytes() == raw


@pytest.mark.parametrize("stage", ["create", "add"])
def test_publication_failure_freezes_until_replay(tmp_path, monkeypatch, stage):
    s, _ = attach(tmp_path, [])
    m = s.manager
    msg = user("durable")

    def fail(*args):
        raise RuntimeError("injected publication failure")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(EntryIndex if stage == "create" else BranchIndex, stage, fail)
            with pytest.raises(SessionError):
                s.agent.append_message(msg)
        assert m.log.frozen and not s.agent.state.messages
        assert msg.id not in m.message_ids and m.entry_count == 1
        before = m.log.path.read_bytes()
        with pytest.raises(SessionError):
            m.commit(reply())
        assert m.log.path.read_bytes() == before
    finally:
        s.close()
    restored, _ = attach(tmp_path, [], sid=m.id)
    try:
        assert restored.agent.active_history() == [msg]
        restored.agent.append_message(reply())
    finally:
        restored.close()


@pytest.mark.parametrize("truncate", [True, False])
def test_changed_eof_blocks_append(tmp_path, truncate):
    m = SessionManager(tmp_path, tmp_path)
    m.commit(user("first"))
    m.commit(reply())
    m.close()
    m = SessionManager(tmp_path, tmp_path, session_id=m.id)
    try:
        path = m.log.path
        raw = path.read_bytes()
        changed = (
            b"".join(raw.splitlines(keepends=True)[:-1]) if truncate else raw + b"extra"
        )
        path.write_bytes(changed)
        head = m.head
        with pytest.raises(SessionError, match="length"):
            m.commit(user("must not append"))
        assert m.log.frozen and m.head == head and path.read_bytes() == changed
    finally:
        m.close()


@pytest.mark.parametrize("kind", ["message", "system_prompt", "entry", "compaction"])
@pytest.mark.parametrize("bad", ["", "   "])
def test_reject_invalid_identity_on_write_and_replay(tmp_path, kind, bad):
    from agent_harness.agent.management import Compaction
    from agent_harness.session.entries import CompactionEntry, MessageEntry, PromptEntry

    m = SessionManager(tmp_path, tmp_path)
    path = m.log.path
    if kind == "system_prompt":
        record = PromptEntry(parent_id=None, message=SystemMessage(id=bad, content=[]))
    elif kind == "compaction":
        record = CompactionEntry(
            parent_id=None,
            data=Compaction(
                id=bad,
                summary="text",
                retained=(),
                before=2,
                after=1,
                model="unit",
                provider="test",
                reason="manual",
            ),
        )
    else:
        record = MessageEntry(parent_id=None, run_id=None, turn=0, message=user("text"))
        if kind == "entry":
            record = record.model_copy(update={"id": bad})
        else:
            record.message.id = bad
    before = path.read_bytes()
    try:
        with pytest.raises(SessionError):
            if kind == "compaction":
                m._commit_compaction(record.data, None)
            else:
                m.append(record)
        assert not m.log.frozen and not m.entry_count and path.read_bytes() == before
    finally:
        m.close()
    path.write_bytes(before + record.model_dump_json().encode() + bytes([10]))
    with pytest.raises(SessionError):
        SessionManager(tmp_path, tmp_path, session_id=m.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("memory", [True, False])
async def test_second_system_prompt_after_compaction_and_fork(tmp_path, memory):
    a, _, _ = fixture_agent()
    m = SessionManager(tmp_path, tmp_path)
    try:
        if not memory:
            s = AgentSession(a, m, lambda _: MODEL, "unit")
        a.set_system_prompt("first")
        second = SystemMessage(content=[TextBlock(text="second")])
        a.append_message(second)
        seed(a)
        await a.compact()
        old = m.head
        a.set_system_prompt(None)
        assert a.state.messages[0] == second
        a.set_system_prompt("new")
        seed(a)
        latest = await a.compact()
        assert second.id not in latest.retained
        if memory:
            s = AgentSession(a, m, lambda _: MODEL, "unit")
        expected = a.state.messages
        leaf = m.head
        if not memory:
            s.command("/tree", old)
            assert second in a.state.messages
            s.command("/tree", leaf)
        s.command("/fork", leaf)
        assert (
            a.state.messages == expected
            and second not in a.active_history()
            and second not in expected
        )
        assert a.last_compaction == s.manager.effective_projection(s.manager.head)[1]
        sid = s.manager.id
        s.close()
    finally:
        m.close()
    restored = SessionManager(tmp_path, tmp_path, session_id=sid)
    try:
        assert restored.effective_projection(restored.head)[0] == expected
    finally:
        restored.close()


@pytest.mark.asyncio
async def test_legacy_summary_chain_normalized_across_fork(tmp_path):
    a, _, _ = fixture_agent()
    m = SessionManager(tmp_path, tmp_path)
    s = AgentSession(a, m, lambda _: MODEL, "unit")
    seed(a)
    first = await a.compact()
    seed(a)
    latest = await a.compact()
    s.close()
    rows = [json.loads(line) for line in m.log.path.read_bytes().splitlines()]
    for row in rows:
        if row["type"] == "compaction":
            del row["data"]["previous_id"]
    raw = b"".join(json.dumps(row).encode() + bytes([10]) for row in rows)
    m.log.path.write_bytes(raw)
    a, _, _ = fixture_agent()
    s = AgentSession(
        a, SessionManager(tmp_path, tmp_path, session_id=m.id), lambda _: MODEL, "unit"
    )
    try:
        assert a.last_compaction.previous_id == first.id
        s.command("/fork", m.head)
        assert (
            a.last_compaction
            == latest
            == s.manager.effective_projection(s.manager.head)[1]
        )
        assert m.log.path.read_bytes() == raw
    finally:
        s.close()


def test_tree_indent_bounded_without_body_reads(tmp_path, monkeypatch):
    s, _ = attach(tmp_path, [])
    try:
        for _ in range(128):
            s.agent.append_message(reply())
        monkeypatch.setattr(s.manager.log, "read", lambda *_: pytest.fail("body read"))
        rows = s.command("/tree", "").splitlines()
        assert len(rows) == 130 and rows[1].startswith("  ")
        assert max(len(row) - len(row.lstrip()) for row in rows) <= 24
        assert "[depth=129]" in rows[-1] and rows[-1].endswith("[active]")
        assert s.manager.head in rows[-1] and "parent=" in rows[-1]
    finally:
        s.close()
