import asyncio
import os
import subprocess
import sys

import pytest

from agent_harness.agent import AgentToolResultMessage, CustomAgentMessage
from agent_harness.agent.progress import MessageCommitted
from agent_harness.cli.main import parse_args
from agent_harness.core.messages import ProviderMessageData, TextBlock
from agent_harness.llm.types import ModelConfig
from agent_harness.session import AgentSession, SessionError, SessionManager
from agent_harness.session.entries import MessageEntry
from tests.test_agent_runtime import batch, call, reply, setup

MODEL = ModelConfig(id="unit", provider="test")


def attach(tmp, steps, *, sid=None, **kwargs):
    agent, client = setup(steps, **kwargs)
    m = SessionManager(tmp / "home", tmp, session_id=sid)
    try:
        return AgentSession(agent, m, lambda alias: MODEL, "unit"), client
    except BaseException:
        m.close()
        raise


@pytest.mark.asyncio
async def test_projection_fork_and_reopen(tmp_path):
    base = reply(TextBlock(text="中文"))
    base.provider_data = ProviderMessageData(
        provider="p",
        protocol="openai-responses",
        endpoint="https://example.invalid",
        model="m",
        prefix_digest="d",
        items=[
            {"type": "reasoning", "encrypted_content": "opaque"},
            {"type": "message", "phase": "final_answer"},
        ],
    )
    s, client = attach(
        tmp_path, [base, reply(TextBlock(text="A")), reply(TextBlock(text="B"))]
    )
    try:
        s.agent.set_system_prompt("first")
        await s.agent.run("初始输入")
        m = s.manager
        sid = m.id
        point = m.head
        s.agent.set_system_prompt("second")
        await s.agent.run("only-A")
        leaf = m.head
        s.command("/tree", point)
        await s.agent.run("only-B")
        assert "only-A" not in client.contexts[-1].model_dump_json()
        assert s.agent.state.messages[0].content[0].text == "first"
        s.command("/tree", leaf)
        expected = s.agent.state.messages
        s.command("/name", "中文分支")
        s.command("/fork", leaf)
        assert s.manager.id != sid and s.manager.header.source_entry == leaf
        assert s.agent.state.messages == expected
        s.agent.append_message(CustomAgentMessage(custom_type="note", data={"v": 1}))
    finally:
        s.close()
    reopened, _ = attach(tmp_path, [], sid=sid)
    try:
        assert reopened.manager.head == leaf and reopened.manager.name == "中文分支"
        assert reopened.agent.state.messages == expected
        assert (
            reopened.agent.state.messages[2].provider_data.items
            == base.provider_data.items
        )
    finally:
        reopened.close()


@pytest.mark.asyncio
async def test_durable_before_event_and_queued_inputs(tmp_path):
    s, client = attach(tmp_path, [reply(), reply(), reply()])
    agent = s.agent
    seen = []

    def listener(event):
        if isinstance(event, MessageCommitted):
            msg = event.message
            assert s.manager.projection(s.manager.head)[0][-1] == msg
            seen.append(msg)
            if len(seen) == 1:
                agent.steer("steer")
                agent.follow_up("follow")

    try:
        await agent.run("start", on_progress=listener)
        assert seen == agent.state.messages == s.manager.projection(s.manager.head)[0]
        assert [m.content[0].text for m in seen if m.role == "user"] == [
            "start",
            "steer",
            "follow",
        ]
    finally:
        s.close()


@pytest.mark.parametrize(
    "damage", ["tail", "version", "parent", "duplicate", "head", "middle"]
)
def test_damaged_log_is_preserved(tmp_path, damage):
    s, _ = attach(tmp_path, [])
    m = s.manager
    path = m.log.path
    s.close()
    lines = path.read_bytes().splitlines()
    if damage == "tail":
        lines.append(b'{"type":')
    if damage == "middle":
        lines.insert(1, b"invalid")
    if damage == "version":
        lines[0] = lines[0].replace(b'"version":1', b'"version":9')
    if damage == "duplicate":
        lines.append(lines[-1])
    if damage == "parent":
        lines[1] = lines[1].replace(b'"parent_id":null', b'"parent_id":"bad"')
    if damage == "head":
        from agent_harness.session.entries import Head

        lines.append(Head(entry_id="bad").model_dump_json().encode())
    raw = b"\n".join(lines) + (b"" if damage == "tail" else b"\n")
    path.write_bytes(raw)
    with pytest.raises(SessionError):
        SessionManager(m.home, m.cwd, session_id=m.id)
    assert path.read_bytes() == raw


@pytest.mark.parametrize(
    "stage", ["before", "intent", "side_effect", "result", "recovery"]
)
def test_abrupt_process_exit(tmp_path, stage):
    src = """
import os,sys
from pathlib import Path
from agent_harness.session import SessionManager
from agent_harness.agent.context import AgentToolResultMessage
from agent_harness.core.messages import AssistantMessage,ToolCallBlock,ToolResultMessage,TextBlock
root=Path(sys.argv[1])
stage=sys.argv[2]
m=SessionManager(root/'home',root)
(root/'id').write_text(m.id)
m.start('run')
calls=[ToolCallBlock(id=k,name='work',arguments={}) for k in ('a','b')]
m.commit(AssistantMessage(content=calls,stop_reason='tool_calls'),'run',1)
if stage!='before': m.tool_start('run',1,'a')
if stage in ('side_effect','result','recovery'): (root/'external').write_text('once')
if stage in ('result','recovery'):
    m.commit(AgentToolResultMessage(message=ToolResultMessage(tool_call_id='a',tool_name='work',content=[TextBlock(text='done')])),'run',1)
if stage=='recovery':
    m.end('run','cancelled')
    m.commit(AgentToolResultMessage(message=ToolResultMessage(tool_call_id='b',tool_name='work',content=[TextBlock(text='not executed')],is_error=True)))
os._exit(19)
"""
    assert (
        subprocess.run(
            [sys.executable, "-c", src, str(tmp_path), stage], timeout=20
        ).returncode
        == 19
    )
    sid = (tmp_path / "id").read_text()
    s, client = attach(tmp_path, [], sid=sid)
    try:
        b = s.agent.state.interrupted_batch
        if stage != "recovery":
            assert b.uncertain_call_id == (
                "a" if stage in ("intent", "side_effect") else None
            )
            for cmd in ("/new", "/reset", "/fork", "/resume", "/tree"):
                with pytest.raises(SessionError):
                    s.command(cmd, "root")
            s.agent.recover_interrupted_run(acknowledge_uncertain_execution=True)
        assert not client.contexts
        assert [
            m.message.tool_call_id
            for m in s.agent.state.messages
            if isinstance(m, AgentToolResultMessage)
        ] == ["a", "b"]
    finally:
        s.close()
    again, _ = attach(tmp_path, [], sid=sid)
    assert not again.agent.state.requires_recovery
    again.close()


def test_writer_lock_and_workspace_scope(tmp_path):
    s, _ = attach(tmp_path, [])
    m = s.manager
    try:
        code = "from agent_harness.session import SessionManager;import sys;SessionManager(sys.argv[1],sys.argv[2],session_id=sys.argv[3])"
        child = subprocess.run(
            [sys.executable, "-c", code, str(m.home), m.cwd, m.id],
            capture_output=True,
            timeout=20,
        )
        assert child.returncode and b"locked" in child.stderr
        for cwd, sid in [(tmp_path / "other", m.id), (tmp_path, "../x")]:
            with pytest.raises(SessionError):
                SessionManager(m.home, cwd, session_id=sid)
    finally:
        s.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["user", "tool_start", "tool_result", "run_end"])
async def test_disk_failure_freezes_run(tmp_path, monkeypatch, stage):
    ran = []
    from agent_harness.tools import tool

    @tool
    def work() -> int:
        ran.append(True)
        return 1

    s, client = attach(tmp_path, [batch(call("a", "work", {})), reply()], tools=(work,))
    m = s.manager
    original = m.log.append

    def append(record):
        kind = record.type
        if isinstance(record, MessageEntry):
            kind = record.message.role
        if kind == {"tool_result": "agent_tool_result"}.get(stage, stage):

            def fail(fd):
                raise OSError("disk full")

            monkeypatch.setattr(os, "fsync", fail)
        original(record)

    monkeypatch.setattr(m.log, "append", append)
    try:
        with pytest.raises(SessionError):
            await s.agent.run("test")
        assert m.log.frozen
        assert bool(ran) == (stage in ("tool_result", "run_end"))
        assert (
            len(client.contexts)
            == {"user": 0, "tool_start": 1, "tool_result": 1, "run_end": 2}[stage]
        )
        from agent_harness.agent.errors import AgentError

        with pytest.raises(AgentError):
            await s.agent.run("blocked")
    finally:
        s.close()


@pytest.mark.asyncio
async def test_cancel_after_durable_append_keeps_message(tmp_path, monkeypatch):
    s, client = attach(tmp_path, [])
    m = s.manager
    original = s._writer.commit

    def commit(message, run_id, turn):
        original(message, run_id, turn)
        assert s.agent.cancel()

    monkeypatch.setattr(s._writer, "commit", commit)
    try:
        with pytest.raises(asyncio.CancelledError):
            await s.agent.run("one")
        assert not client.contexts
        assert len(s.agent.state.messages) == 1
        assert m.projection(m.head)[0] == s.agent.state.messages
    finally:
        s.close()


@pytest.mark.asyncio
async def test_multi_call_branch_points_and_user_preview(tmp_path):
    s, _ = attach(tmp_path, [batch(call("one"), call("two")), reply()])
    try:
        await s.agent.run("original user input")
        m = s.manager
        root, user, calls, one, two, end = m.branch(m.head)
        for node in (calls, one):
            for cmd in ("/tree", "/fork"):
                with pytest.raises(SessionError):
                    s.command(cmd, node.id)
                assert m.head == end.id
        s.command("/tree", two.id)
        assert s.agent.state.messages[-1].message.tool_call_id == "two"
        assert "original user input" in s.command("/tree", user.id)
        assert m.head == root.id and not s.agent.state.messages
    finally:
        s.close()


def test_model_mapping_and_override(tmp_path):
    s, _ = attach(tmp_path, [])
    sid = s.manager.id
    s.close()
    m = SessionManager(tmp_path / "home", tmp_path, session_id=sid)
    agent, _ = setup([])
    changed = ModelConfig(id="different", provider="trusted")
    try:
        with pytest.raises(SessionError, match="mapping"):
            AgentSession(agent, m, lambda _: changed, "unit")
        s = AgentSession(agent, m, lambda _: changed, "new", override="new")
        assert m.projection(m.head)[1].provider_id == "trusted"
    finally:
        m.close()


def test_lazy_empty_session_and_no_session_args(tmp_path):
    manager = SessionManager(tmp_path / "home", tmp_path, deferred=True)
    agent, _ = setup([])
    s = AgentSession(agent, manager, lambda _: MODEL, "unit")
    assert not manager.directory.exists()
    s.command("/name", "保存")
    assert manager.log.path.exists()
    s.close()
    assert parse_args(["run", "--no-session", "test"]).no_session
    with pytest.raises(SystemExit):
        parse_args(["--continue", "--no-session"])


@pytest.mark.asyncio
async def test_approval_crash_recovery_forbidden_model_actions(tmp_path):
    code = """
import os,sys,asyncio
from pathlib import Path
from tests.test_agent_runtime import setup,batch,call
from agent_harness.session import SessionManager,AgentSession
from agent_harness.agent.progress import PermissionRequested
from agent_harness.tools import ToolExecutor,ToolContext
from agent_harness.tools.approval import ApprovalBroker
from agent_harness.tools.builtins import Builtins
from agent_harness.agent import Agent,AgentConfig
from agent_harness.llm.types import ModelConfig
from tests.test_agent_runtime import Scripted
root=Path(sys.argv[1]);m=SessionManager(root/'home',root)
(root/'id').write_text(m.id)
suite=Builtins(root,broker=ApprovalBroker())
model=ModelConfig(provider='test',id='unit')
agent=Agent(AgentConfig(model=model),Scripted([batch(call('w','write',{'path':'actual','content':'x'}))]),ToolExecutor(suite),suite.active(),ToolContext(root))
s=AgentSession(agent,m,lambda _:model,'unit')
agent.subscribe(lambda e:os._exit(23) if isinstance(e,PermissionRequested) else None)
asyncio.run(agent.run('write'))
"""
    out = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path)], cwd=os.getcwd(), timeout=20
    )
    assert out.returncode == 23
    s, _ = attach(tmp_path, [], sid=(tmp_path / "id").read_text())
    try:
        assert s.agent.state.interrupted_batch.unstarted_call_ids == ("w",)
        s.agent.recover_interrupted_run()
        assert not (tmp_path / "actual").exists()
    finally:
        s.close()


def test_crash_mid_recovery_keeps_only_remaining_calls(tmp_path):
    agent, _ = setup([])
    m = SessionManager(tmp_path / "home", tmp_path)
    s = AgentSession(agent, m, lambda _: MODEL, "unit")
    s._writer.start("r")
    s._writer.commit(batch(call("one"), call("two")), "r", 1)
    s._writer.tool_start("r", 1, "one")
    s.close()
    code = """
from pathlib import Path
import os,sys
from tests.test_session import attach
s,_=attach(Path(sys.argv[1]),[],sid=sys.argv[2])
commit=s._writer.commit
def crash_after_message(*args):
    commit(*args)
    os._exit(27)
s._writer.commit=crash_after_message
s.agent.recover_interrupted_run(acknowledge_uncertain_execution=True)
"""
    child = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path), m.id], timeout=20
    )
    assert child.returncode == 27
    s, _ = attach(tmp_path, [], sid=m.id)
    try:
        batch_state = s.agent.state.interrupted_batch
        assert (
            batch_state.uncertain_call_id is None
            and batch_state.unstarted_call_ids == ("two",)
        )
        s.agent.recover_interrupted_run()
        assert [
            msg.details["error_code"]
            for msg in s.agent.state.messages
            if isinstance(msg, AgentToolResultMessage)
        ] == ["execution_unknown", "not_executed"]
    finally:
        s.close()


def test_session_refuses_known_credentials_and_unsealed_fork(tmp_path):
    s, _ = attach(tmp_path, [])
    m = s.manager
    m.secrets = {"synthetic-test-value"}
    with pytest.raises(SessionError):
        s.command("/name", "synthetic-test-value")
    assert m.log.frozen and b"synthetic-test-value" not in m.log.path.read_bytes()
    s.close()
    partial = SessionManager(m.home, m.cwd, source=(m.id, m.head))
    partial.close()
    with pytest.raises(SessionError, match="Incomplete fork"):
        SessionManager(m.home, m.cwd, session_id=partial.id)


@pytest.mark.asyncio
async def test_busy_agent_cannot_seed_new_session(tmp_path):
    s, _ = attach(tmp_path, [reply()])
    dest = SessionManager(s.manager.home, tmp_path, deferred=True)
    attempts = []

    def listener(event):
        if isinstance(event, MessageCommitted):
            try:
                AgentSession(s.agent, dest, lambda _: MODEL, "unit")
            except SessionError:
                attempts.append(event)

    try:
        result = await s.agent.run("hello", on_progress=listener)
        assert result.completed and len(attempts) == 2
        assert not dest.nodes and not dest.log.path.exists()
    finally:
        dest.close()
        s.close()


def test_interrupted_agent_cannot_seed_new_session(tmp_path):
    s, _ = attach(tmp_path, [])
    m = s.manager
    s._writer.start("r")
    s._writer.commit(batch(call("one"), call("two")), "r", 1)
    s._writer.tool_start("r", 1, "one")
    s.close()
    s, client = attach(tmp_path, [], sid=m.id)
    dest = SessionManager(m.home, tmp_path, deferred=True)
    try:
        with pytest.raises(SessionError):
            AgentSession(s.agent, dest, lambda _: MODEL, "unit")
        assert not dest.nodes and not dest.log.path.exists()
        assert s.agent.state.interrupted_batch.uncertain_call_id == "one"
        s.agent.recover_interrupted_run(acknowledge_uncertain_execution=True)
        history, _ = s.manager.projection(s.manager.head)
        assert [
            msg.details["error_code"]
            for msg in history
            if isinstance(msg, AgentToolResultMessage)
        ] == ["execution_unknown", "not_executed"]
        assert not client.contexts
    finally:
        dest.close()
        s.close()


@pytest.mark.parametrize("command", ["/tree", "/fork"])
@pytest.mark.parametrize("failure", ["history", "mapping", "missing"])
def test_rejected_branch_preserves_log_and_session_list(tmp_path, command, failure):
    s, _ = attach(tmp_path, [])
    m = s.manager
    try:
        target = m.head
        if failure == "history":
            s._writer.commit(batch(call("a")))
            target = m.head
            from agent_harness.core.messages import ToolResultMessage

            s._writer.commit(
                ToolResultMessage(tool_call_id="a", tool_name="multiply", content=[])
            )
        s.change_model("other")
        head = m.head
        previous = s.agent.state.messages
        before = m.log.path.read_bytes()

        def select(alias):
            if failure == "missing":
                raise ValueError("Unknown alias")
            return ModelConfig(id="changed", provider="test")

        s.select = select
        with pytest.raises(
            (ValueError, SessionError),
            match={
                "history": "unresolved",
                "missing": "Unknown alias",
                "mapping": "mapping changed",
            }[failure],
        ):
            s.command(command, target)
        assert s.manager is m and m.head == head and s.alias == "other"
        assert s.agent.state.messages == previous
        assert m.log.path.read_bytes() == before
        assert m.list_ids(m.home, m.cwd) == [m.id]
    finally:
        s.close()


def test_root_navigation_and_fork_restore_model(tmp_path):
    s, _ = attach(tmp_path, [])
    m = s.manager
    try:
        s.command("/tree", "root")
        point = m.head
        s.command("/fork", point)
        fork_id = s.manager.id
        assert s.alias == "unit" and not s.agent.state.messages
    finally:
        s.close()
    for sid in (m.id, fork_id):
        restored, _ = attach(tmp_path, [], sid=sid)
        try:
            assert restored.alias == "unit"
            assert not restored.agent.state.messages
            if sid == m.id:
                assert restored.manager.head == point
        finally:
            restored.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_type", ["agent_tool_result", "import_ready", None])
async def test_import_is_published_only_after_completion(
    tmp_path, monkeypatch, fail_type
):
    source, _ = setup([batch(call("executed")), reply()])
    result = await source.run("original")
    original = source.active_history()
    assert result.completed and result.tool_call_count == 1
    m = SessionManager(tmp_path / "home", tmp_path, deferred=True)
    write = m.log.append

    def fail(record):
        if getattr(getattr(record, "message", None), "role", record.type) == fail_type:
            raise OSError("injected import failure")
        write(record)

    monkeypatch.setattr(m.log, "append", fail)
    try:
        if fail_type:
            with pytest.raises(OSError):
                AgentSession(source, m, lambda _: MODEL, "unit")
            assert source.active_history() == original and not source.requires_recovery
        else:
            AgentSession(source, m, lambda _: MODEL, "unit")
    finally:
        m.close()
    if fail_type:
        before = m.log.path.read_bytes()
        for inspect in (True, False):
            with pytest.raises(SessionError, match="Incomplete history import"):
                SessionManager(m.home, m.cwd, session_id=m.id, inspect_only=inspect)
        assert m.log.path.read_bytes() == before
    else:
        restored, _ = attach(tmp_path, [], sid=m.id)
        try:
            assert restored.agent.active_history() == original
            assert not restored.agent.requires_recovery
        finally:
            restored.close()


def test_legacy_partial_import_is_not_a_recoverable_run(tmp_path):
    m = SessionManager(tmp_path / "home", tmp_path)
    m.commit(batch(call("executed-elsewhere")))
    m.close()
    with pytest.raises(SessionError, match="execution cannot be inferred"):
        SessionManager(m.home, m.cwd, session_id=m.id)


def test_process_exit_during_history_import(tmp_path):
    code = """
import asyncio,os,sys
from pathlib import Path
from tests.test_agent_runtime import setup,batch,call,reply
from tests.test_session import MODEL
from agent_harness.session import AgentSession,SessionManager
root=Path(sys.argv[1])
agent,_=setup([batch(call("executed")),reply()])
asyncio.run(agent.run("original"))
m=SessionManager(root/"home",root)
(root/"id").write_text(m.id)
commit=m.commit
def crash(msg,*args):
    commit(msg,*args)
    if msg.role=="assistant":
        os._exit(37)
m.commit=crash
AgentSession(agent,m,lambda _:MODEL,"unit")
"""
    child = subprocess.run([sys.executable, "-c", code, str(tmp_path)], timeout=20)
    assert child.returncode == 37
    with pytest.raises(SessionError, match="Incomplete history import"):
        SessionManager(
            tmp_path / "home", tmp_path, session_id=(tmp_path / "id").read_text()
        )
