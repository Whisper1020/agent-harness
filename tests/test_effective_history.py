import asyncio
import weakref

import pytest

from agent_harness.agent.errors import AgentBusyError, AgentRecoveryRequiredError
from agent_harness.agent.progress import MessageCommitted, TurnStart
from agent_harness.core.messages import TextBlock, Usage, UserMessage
from agent_harness.llm.errors import ModelProtocolError
from agent_harness.session import SessionError
from tests.test_agent_runtime import batch, call, reply, setup
from tests.test_session import attach


def user(text):
    return UserMessage(content=[TextBlock(text=text)])


@pytest.mark.asyncio
async def test_memory_history_survives_replacement(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    seen = []

    async def transform(messages):
        seen.append([m.content[0].text for m in messages if m.role == "user"])
        if messages[0].content[0].text in ("summary", "original") and len(messages) > 1:
            messages[0].content[0].text = "only in model input"
        return messages

    agent, client = setup(
        [reply(), batch(call("used")), reply(), batch(call("used"))],
        transform_context=transform,
    )
    await agent.run("original")
    await agent.run("use tool")
    original = agent.active_history()
    agent._replace_effective_history([], summary="summary")
    assert len(agent.state.messages) == 1
    assert (await agent.run("again")).stop_reason == "protocol_error"
    assert seen[-1] == ["summary", "again"]
    assert len(client.contexts[-1].messages) == 2
    assert agent.state.messages[0].content[0].text == "summary"
    assert agent.active_history()[:-1] == original
    original[0].content.clear()
    assert agent.active_history()[0].content[0].text == "original"
    assert list(tmp_path.iterdir()) == []
    agent.reset()
    assert not agent.active_history()
    client.steps.extend([batch(call("used")), reply()])
    assert (await agent.run("reuse after reset")).completed


@pytest.mark.asyncio
async def test_turn_replacement_preserves_commits_and_counts():
    usage = Usage(input_tokens=2, output_tokens=3)
    agent, client = setup([batch(call(), usage=usage), reply(usage=usage)])
    events = []

    agent._history_plan = lambda turn: (
        ([events[0].id], "summary") if turn == 2 else None
    )

    def listen(event):
        if isinstance(event, MessageCommitted):
            events.append(event.message)

    result = await agent.run("original", on_progress=listen)
    assert result.completed and result.new_messages == tuple(events)
    assert agent.active_history() == events and len(events) == 4
    assert len(agent.state.messages) == 3
    assert [m.content[0].text for m in client.contexts[-1].messages] == [
        "summary",
        "original",
    ]
    assert (result.turn_count, result.model_call_count, result.tool_call_count) == (
        2,
        2,
        1,
    )
    assert result.usage == Usage(input_tokens=4, output_tokens=6)


@pytest.mark.asyncio
async def test_recovery_uses_original_position_after_replacement():
    agent, _ = setup([reply(), batch(call("pending"))])
    await agent.run("previous run")
    agent._replace_effective_history([])
    refused = []

    def cancel(event):
        if isinstance(event, MessageCommitted) and event.message.role == "assistant":
            try:
                agent._replace_effective_history([])
            except AgentBusyError:
                refused.append(True)
            agent.cancel()

    with pytest.raises(asyncio.CancelledError):
        await agent.run("start tool", on_progress=cancel)
    result = agent.state.last_result
    assert refused == [True] and result.stop_reason == "cancelled"
    pending = agent.interrupted_batch
    assert agent.active_history()[pending.assistant_index].id == pending.assistant_id
    assert pending.assistant_index >= len(agent.state.messages)
    with pytest.raises(AgentRecoveryRequiredError):
        agent._replace_effective_history([])
    agent.recover_interrupted_run()
    assert agent.active_history()[-1].details["error_code"] == "not_executed"
    assert agent.state.messages[-1] == agent.active_history()[-1]


@pytest.mark.asyncio
async def test_persistent_projection_navigation_and_branch_ids(tmp_path):
    s, client = attach(tmp_path, [reply(), batch(call("local")), reply()])
    try:
        a = s.agent
        await a.run("shared")
        shared = s.manager.head
        await a.run("first branch")
        original_id, leaf = s.manager.id, s.manager.head
        raw = a.active_history()
        path = s.manager.log.path
        before = path.read_bytes()
        ref = weakref.ref(a._state.messages[0])
        a._replace_effective_history([])
        assert ref() is None and a._history._memory is None
        assert not a.state.messages and a.active_history() == raw
        assert path.read_bytes() == before
        s.change_model("alternate")
        assert not a.state.messages and a.active_history() == raw
        s.command("/tree", shared)
        assert a.active_history() == a.state.messages == raw[:2]
        s.command("/fork", shared)
        client.steps.extend([batch(call("local")), reply()])
        assert (await a.run("same ID on sibling")).completed
        s.command("/resume", original_id)
        s.command("/tree", leaf)
        assert a.active_history() == raw
        a._replace_effective_history([])
        client.steps.append(batch(call("local")))
        assert (await a.run("duplicate in source")).stop_reason == "protocol_error"
        s.command("/reset", "")
        assert a.active_history() == a.state.messages == []
    finally:
        s.close()


@pytest.mark.asyncio
async def test_failed_assistant_write_never_indexes_call(tmp_path, monkeypatch):
    s, _ = attach(tmp_path, [batch(call("never"))])
    m = s.manager
    append = m.log.append

    def fail(record):
        if getattr(getattr(record, "message", None), "role", None) == "assistant":
            raise SessionError("simulated disk failure")
        append(record)

    monkeypatch.setattr(m.log, "append", fail)
    try:
        with pytest.raises(SessionError):
            await s.agent.run("test")
        assert m.log.frozen
        assert "never" not in m.call_ids | s.agent._history.used_call_ids
        assert [msg.role for msg in s.agent.state.messages] == ["user"]
        assert tuple(s.agent.state.messages) == s.agent.state.last_result.new_messages
    finally:
        s.close()
    restored, _ = attach(tmp_path, [], sid=m.id)
    try:
        assert restored.agent.active_history() == restored.agent.state.messages
        assert [msg.role for msg in restored.agent.active_history()] == ["user"]
    finally:
        restored.close()


def test_invalid_projection_is_atomic():
    a, _ = setup([])
    a.append_message(user("keep"))
    with pytest.raises(ValueError):
        a._replace_effective_history(["missing"])
    assert a.state.messages == a.active_history()


@pytest.mark.asyncio
async def test_model_turn_does_not_read_full_session_after_replacement(
    tmp_path, monkeypatch
):
    s, client = attach(tmp_path, [reply()])
    try:
        for n in range(128):
            s.agent.append_message(user(f"{n} " + "original" * 128))
        s.agent._replace_effective_history([], summary="summary")
        with monkeypatch.context() as guard:
            guard.setattr(
                s.manager, "projection", lambda *_: pytest.fail("loaded full branch")
            )
            result = await s.agent.run("continue")
        assert result.completed
        assert len(s.agent.active_history()) == 130
        assert len(s.agent.state.messages) == 3
        assert [m.content[0].text for m in client.contexts[-1].messages] == [
            "summary",
            "continue",
        ]
    finally:
        s.close()


@pytest.mark.asyncio
async def test_runtime_owns_selection_and_rejects_partial_tool_history():
    agent, client = setup([batch(call("id")), reply()])
    attempts = []

    def observer(event):
        if isinstance(event, TurnStart):
            try:
                agent._replace_effective_history([])
            except AgentBusyError:
                attempts.append(event.turn_index)

    agent.subscribe(observer)
    selections = []

    def select(turn):
        selections.append(turn)
        if turn == 2:
            return ([agent.active_history()[1].id], None)

    agent._history_plan = select
    result = await agent.run("run", on_progress=observer)
    assert selections == [1, 2] and attempts == [1, 1, 2, 2]
    assert result.stop_reason == "context_error" and len(client.contexts) == 1
    original = agent.active_history()
    assert agent.state.messages == original and len(original) == 3
    with pytest.raises(ModelProtocolError):
        agent._replace_effective_history([original[1].id])
    altered = original[1].model_copy(deep=True)
    altered.content[0].arguments = {"spoof": True}
    with pytest.raises((TypeError, ValueError)):
        agent._replace_effective_history([altered])
    agent._replace_effective_history(
        [altered.id, original[2].message.id], summary="note"
    )
    assert agent.state.messages[1:] == original[1:]


@pytest.mark.asyncio
async def test_bound_navigation_cannot_bypass_agent_session(tmp_path):
    from agent_harness.session.entries import BranchModelEntry, Head

    s, _ = attach(tmp_path, [batch(call("local")), reply()])
    try:
        m = s.manager
        parent = m.head
        await s.agent.run("child")
        before = m.log.path.read_bytes()
        for action in (
            lambda: m.navigate(parent),
            lambda: m.append(Head(entry_id=parent)),
            lambda: m.append(
                BranchModelEntry(
                    parent_id=parent, alias="x", model_id="x", provider_id="x"
                )
            ),
        ):
            with pytest.raises(SessionError, match="AgentSession"):
                action()
        assert m.log.path.read_bytes() == before
        assert s.agent.active_history() == s.agent.state.messages
        stale_id = s.agent.active_history()[-1].id
        s.command("/tree", parent)
        assert m.call_ids == s.agent._history.used_call_ids == set()
        with pytest.raises(ValueError, match="current branch"):
            s.agent._replace_effective_history([stale_id])
        assert s.agent.active_history() == s.agent.state.messages == []
    finally:
        s.close()
