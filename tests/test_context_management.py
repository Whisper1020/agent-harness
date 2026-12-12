import asyncio
import subprocess
import sys

import pytest

from agent_harness.agent.errors import AgentBusyError, AgentContextError
from agent_harness.agent.management import count_text, estimate
from agent_harness.agent.progress import (
    CompactionEnd,
    CompactionStart,
    ContextUsageUpdated,
    MessageCommitted,
    RunStart,
)
from agent_harness.cli.main import project_prompt
from agent_harness.core.messages import TextBlock, Usage
from agent_harness.llm.errors import ContextOverflow, ModelRequestError
from agent_harness.llm.types import ContextPolicy, ModelContext, RequestOptions
from agent_harness.session import AgentSession, SessionError, SessionManager
from agent_harness.session.entries import CompactionEntry
from agent_harness.tools import ToolRegistry
from tests.test_agent_runtime import batch, call, reply, setup
from tests.test_cli import controller
from tests.test_effective_history import user
from tests.test_session import MODEL


def fixture_agent(steps=(), *, window=None, auto=True, margin=None):
    a, c = setup(steps)
    model = MODEL.model_copy(update={"context_window": window})
    policy = ContextPolicy(
        auto=auto, keep_recent_tokens=1, safety_margin=margin, summary_tokens=100
    )
    a.set_config(
        a._config.model_copy(
            update={
                "model": model,
                "context": policy,
                "request_options": RequestOptions(max_tokens=100),
            }
        )
    )
    summaries = []

    async def complete(model, ctx, opts):
        assert ctx.tools == [] and opts.max_retries == 0 and opts.timeout
        summaries.append(ctx)
        return reply(
            TextBlock(text="Goal: remember KEY. Progress: retained."),
            usage=Usage(input_tokens=3, output_tokens=4),
        )

    c.complete = complete
    return a, c, summaries


def seed(a):
    a.append_message(user("OLD KEY " + "sample " * 150))
    a.append_message(reply(TextBlock(text="RECENT")))


def test_budget_and_project_context(tmp_path):
    p = tmp_path / "AGENTS.md"
    p.write_text("项目" * 12000, encoding="utf8")
    prompt = project_prompt(tmp_path)
    assert str(p) in prompt and len(prompt.encode()) < 17000
    assert count_text("中文中文") > count_text("word")
    a, c, _ = fixture_agent(window=500)
    ctx = ModelContext(messages=[user("abc")], tools=a._tools.get_definitions())
    u = estimate(ctx, a._config.model, a._config.request_options, a._config.context)
    assert u.hard == 400 and u.threshold == 350 and u.tools > 0 and u.messages > 0
    assert estimate(ctx, MODEL, None, ContextPolicy()).window is None


@pytest.mark.asyncio
async def test_prompt_schema_and_system_survive():
    a, c, _ = fixture_agent([reply()])
    a.set_config(a._config.model_copy(update={"application_prompt": "project abc"}))
    a.set_system_prompt("additional guide")
    seed(a)
    u = await a.context_usage()
    assert u.systems and u.tools
    await a.compact()
    await a.run("next")
    assert (
        "multiply" in c.contexts[-1].messages[0].content[0].text
        and "additional guide" in c.contexts[-1].model_dump_json()
    )
    a.set_active_tools(ToolRegistry().select([]))
    assert (await a.context_usage()).tools == 0


@pytest.mark.asyncio
async def test_manual_repeated_session_projection(tmp_path):
    a, c, sums = fixture_agent()
    m = SessionManager(tmp_path / "home", tmp_path)
    s = AgentSession(a, m, lambda _: MODEL, "unit")
    try:
        seed(a)
        old = m.head
        raw = a.active_history()
        data = await a.compact("preserve KEY")
        assert (
            data.reason == "manual"
            and data.after < data.before
            and data.usage.output_tokens == 4
        )
        assert a.state.last_result is None and a.active_history() == raw
        first = m.head
        a.append_message(user("NEW " + "more " * 150))
        a.append_message(reply(TextBlock(text="latest")))
        await a.compact()
        assert len(sums) == 2 and "previous_summary" in sums[-1].model_dump_json()
        assert "OLD KEY" not in sums[-1].model_dump_json()
        leaf = m.head
        s.command("/tree", old)
        assert a.last_compaction is None and a.state.messages == raw
        s.command("/tree", first)
        assert a.last_compaction == data
        s.command("/fork", leaf)
        assert len(a.active_history()) == 4 and len(a.state.messages) == 2
        sid = s.manager.id
    finally:
        s.close()
    code = """from tests.test_session import attach
from pathlib import Path
import sys
s,c=attach(Path(sys.argv[1]),[],sid=sys.argv[2])
assert len(s.agent.active_history())==4 and len(s.agent.state.messages)==2
assert s.agent.last_compaction.reason=='manual' and not c.contexts
s.close()"""
    subprocess.run(
        [sys.executable, "-c", code, str(tmp_path), sid], check=True, timeout=20
    )


@pytest.mark.asyncio
async def test_threshold_control_and_stats():
    a, c, sums = fixture_agent([batch(call()), reply()], window=2000, margin=1500)
    seed(a)
    events = []

    def observe(e):
        events.append(e)
        if (
            isinstance(e, CompactionStart)
            and sum(isinstance(x, CompactionStart) for x in events) == 1
        ):
            a.steer("also keep steering")
            a.follow_up("later")

    c.steps.append(reply())
    result = await a.run("current", on_progress=observe)
    assert (
        result.completed
        and result.compaction_successes
        and result.summary_calls == len(sums)
    )
    assert result.model_call_count == len(c.contexts) + len(sums)
    assert result.turn_count == len(c.contexts)
    assert result.summary_usage.input_tokens == 3 * len(sums)
    assert "also keep steering" in c.contexts[0].model_dump_json()
    assert "later" not in c.contexts[0].model_dump_json()
    assert any(isinstance(e, ContextUsageUpdated) for e in events)
    assert all(m.role != "custom" for m in result.new_messages)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [ContextOverflow("capacity"), ModelRequestError("network")]
)
async def test_overflow_only_once(error):
    a, c, sums = fixture_agent([error, ContextOverflow("again")])
    seed(a)
    result = await a.run("current")
    assert result.stop_reason == "model_error" and result.tool_call_count == 0
    expected = int(isinstance(error, ContextOverflow))
    assert len(sums) == expected and len(c.contexts) == 1 + expected


@pytest.mark.asyncio
async def test_disabled_and_summary_input_capacity():
    a, c, sums = fixture_agent([reply()], window=160, auto=False)
    seed(a)
    r = await a.run("task")
    assert r.stop_reason == "context_error" and not c.contexts and not sums
    with pytest.raises(AgentContextError, match="capacity"):
        await a.compact()
    assert not sums and not a.last_compaction


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["empty", "length", "large", "failure"])
async def test_invalid_summary_is_atomic(invalid):
    a, c, _ = fixture_agent()
    seed(a)

    async def fail(*args):
        if invalid == "failure":
            raise ModelRequestError("error")
        return reply(
            TextBlock(
                text={"empty": "", "large": "huge " * 3000, "length": "x"}[invalid]
            ),
            reason="length" if invalid == "length" else "stop",
        )

    c.complete = fail
    before = a.state
    with pytest.raises(AgentContextError):
        await a.compact()
    assert before == a.state and not a.last_compaction


@pytest.mark.asyncio
async def test_persistence_failure_and_cancel(tmp_path, monkeypatch):
    a, c, _ = fixture_agent()
    m = SessionManager(tmp_path / "home", tmp_path)
    s = AgentSession(a, m, lambda _: MODEL, "unit")
    seed(a)
    before = a.state.messages
    started = asyncio.Event()
    original = c.complete

    async def wait(*args):
        started.set()
        await asyncio.Future()

    c.complete = wait
    app, lines = controller(a)
    try:
        app.submit("/context")
        await app.task
        assert "Estimated input" in lines[-1]
        app.submit("/compact remember")
        await asyncio.wait_for(started.wait(), 2)
        with pytest.raises(AgentBusyError):
            await a.run("blocked")
        with pytest.raises(SessionError):
            s.command("/fork", "root")
        app.submit("/cancel")
        await app.task
        assert a.state.messages == before and not a.is_running
        c.complete = original

        def broken(record):
            raise SessionError("disk failure")

        monkeypatch.setattr(m.log, "append", broken)
        with pytest.raises(SessionError, match="disk failure"):
            await a.compact()
        assert a.state.messages == before and not a.last_compaction and m.log.frozen
    finally:
        await app.close()
        s.close()


@pytest.mark.asyncio
async def test_compact_completed_tool_batch_mid_run_and_keep_identity(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    a, c, sums = fixture_agent(
        [batch(call("first"), call("second")), reply(), batch(call("first"))],
        window=8000,
    )
    seed(a)
    before = await a.context_usage()
    policy = a._config.context.model_copy(
        update={"safety_margin": before.hard - before.total - 100}
    )
    a.set_config(a._config.model_copy(update={"context": policy}))

    def observe(event):
        if isinstance(event, CompactionStart):
            a.steer("keep THIS new instruction")

    result = await a.run("TASK", on_progress=observe)
    assert (
        result.completed and result.tool_call_count == 2 and result.summary_calls == 1
    )
    assert result.turn_count == 2 and result.model_call_count == 3
    raw = c.contexts[-1].messages
    assert [m.role for m in raw] == [
        "user",
        "user",
        "assistant",
        "tool",
        "tool",
        "user",
    ]
    assert (
        raw[1].content[0].text == "TASK"
        and raw[-1].content[0].text == "keep THIS new instruction"
    )
    assert (
        sum(
            m.role == "user" and m.content[0].text == "TASK"
            for m in result.new_messages
        )
        == 1
    )
    assert len(sums) == 1 and list(tmp_path.iterdir()) == []
    await a.compact()
    assert (await a.run("another task")).stop_reason == "protocol_error"


@pytest.mark.asyncio
async def test_short_failure_fallback_and_cancel_before_publish():
    a, c, sums = fixture_agent([reply(), reply()], window=3000)
    assert (await a.run("short")).completed and not sums
    seed(a)
    policy = a._config.context.model_copy(update={"safety_margin": 2900})
    a.set_config(a._config.model_copy(update={"context": policy}))

    async def bad(*args):
        return reply(TextBlock(text=""), reason="length")

    c.complete = bad
    result = await a.run("next")
    assert (
        result.completed
        and result.summary_calls == 1
        and result.compaction_successes == 0
    )
    assert a.last_compaction is None
    entered = asyncio.Event()

    async def waiting(*args):
        entered.set()
        await asyncio.Future()

    c.complete = waiting
    task = asyncio.create_task(a.run("cancel now"))
    await asyncio.wait_for(entered.wait(), 2)
    assert a.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert a.last_compaction is None and not a.is_running
    assert len(c.contexts) == 2 and a.state.last_result.stop_reason == "cancelled"


@pytest.mark.asyncio
async def test_crash_after_compaction_append_before_install(tmp_path):
    code = """import asyncio,os,sys
from pathlib import Path
from tests.test_context_management import fixture_agent,seed
from tests.test_session import MODEL
from agent_harness.session import AgentSession,SessionManager
root=Path(sys.argv[1])
a,_,_=fixture_agent()
m=SessionManager(root/'home',root)
s=AgentSession(a,m,lambda _:MODEL,'unit')
seed(a)
(root/'id').write_text(m.id)
write=m._commit_compaction
def crash(data,source):
    write(data,source)
    os._exit(36)
m._commit_compaction=crash
asyncio.run(a.compact())
"""
    child = subprocess.run([sys.executable, "-c", code, str(tmp_path)], timeout=25)
    assert child.returncode == 36
    from tests.test_session import attach

    s, client = attach(tmp_path, [], sid=(tmp_path / "id").read_text())
    try:
        assert s.agent.last_compaction.reason == "manual"
        assert s.agent.state.messages[0].role == "context_summary"
        assert len(s.agent.active_history()) == 2 and not client.contexts
    finally:
        s.close()


@pytest.mark.asyncio
async def test_real_adapter_overflow_detection(monkeypatch):
    import httpx

    from agent_harness.config import AppConfig
    from agent_harness.llm.client import ModelClient
    from agent_harness.llm.types import ProviderConfig

    monkeypatch.setenv("CONTEXT_TEST_KEY", "fake")

    def reject(request):
        return httpx.Response(
            400,
            json={
                "error": {
                    "type": "invalid_request_error",
                    "code": "context_length_exceeded",
                    "message": "too long",
                }
            },
        )

    transport = httpx.MockTransport(reject)
    monkeypatch.setattr(
        httpx.AsyncClient, "_transport_for_url", lambda self, url: transport
    )
    for protocol in ("openai-completions", "openai-responses"):
        p = ProviderConfig(
            id=MODEL.provider,
            base_url="https://example.invalid/v1",
            api_key_env="CONTEXT_TEST_KEY",
            api_protocol=protocol,
        )
        client = ModelClient(AppConfig(providers={p.id: p}, models={"m": MODEL}))
        with pytest.raises(ContextOverflow):
            await client.complete(
                MODEL,
                ModelContext(messages=[user("test")]),
                RequestOptions(max_retries=0),
            )


@pytest.mark.asyncio
async def test_import_all_memory_checkpoints_and_no_hidden_files(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    a, c, sums = fixture_agent()
    seed(a)
    first = await a.compact()
    seed(a)
    second = await a.compact()
    a.append_message(user("after second"))
    expected = a.state.messages
    original = a.active_history()
    assert not list(tmp_path.iterdir())
    m = SessionManager(tmp_path / "session_home", tmp_path)
    s = AgentSession(a, m, lambda _: MODEL, "unit")
    try:
        checkpoints = [n for n in m.nodes.values() if n.type == "compaction"]
        assert [n.data.id for n in checkpoints] == [first.id, second.id]
        assert (
            m.effective_projection(m.head)[0] == expected
            and m.active_history() == original
        )
    finally:
        s.close()


@pytest.mark.asyncio
async def test_protected_large_task_not_summarized_and_no_retry_on_partial_stream():
    a, c, sums = fixture_agent([reply()], window=650)
    seed(a)
    task = "must keep " * 2000
    r = await a.run(task)
    assert (
        r.stop_reason == "context_error"
        and a.active_history()[-1].content[0].text == task
    )
    assert not c.contexts and not a.last_compaction
    a, c, sums = fixture_agent()
    from agent_harness.llm.events import StreamStartEvent

    async def partial(*args):
        yield StreamStartEvent(message_id="partial")
        raise ContextOverflow("late rejection")

    c.stream = partial
    r = await a.run("task")
    assert r.stop_reason == "model_error" and r.model_call_count == 1 and not sums


@pytest.mark.asyncio
async def test_manual_compaction_rejects_pending_recovery():
    a, c, sums = fixture_agent([batch(call("pending"))])
    from agent_harness.agent.errors import AgentRecoveryRequiredError
    from agent_harness.agent.progress import MessageCommitted

    def stop(e):
        if isinstance(e, MessageCommitted) and e.message.role == "assistant":
            a.cancel()

    with pytest.raises(asyncio.CancelledError):
        await a.run("start tool", on_progress=stop)
    with pytest.raises(AgentRecoveryRequiredError):
        await a.compact()
    assert a.interrupted_batch.unstarted_call_ids == ("pending",) and not sums


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["rewrite", "duplicate", "reverse", "remove"])
async def test_protected_projection_must_match_task_and_steering(change):
    a, c, sums = fixture_agent([reply()], window=3000, margin=2600)
    seed(a)

    async def transform(messages):
        if messages[0].role == "context_summary":
            if change == "rewrite":
                messages[-1].content[0].text = "replacement"
            elif change == "duplicate":
                messages.append(messages[-1])
            elif change == "reverse":
                messages[-2:] = messages[-2:][::-1]
            else:
                messages.pop()
        return messages

    a._transform = transform

    def listener(e):
        if isinstance(e, RunStart):
            a.steer("constraint")

    result = await a.run("task", on_progress=listener)
    assert result.completed and len(sums) == 1 and not a.last_compaction
    assert [m.content[0].text for m in c.contexts[0].messages[-2:]] == [
        "task",
        "constraint",
    ]


@pytest.mark.asyncio
async def test_summary_uses_filtered_history_and_previous_summary():
    a, c, sums = fixture_agent()

    async def filter_context(messages):
        for m in messages:
            if m.role == "user":
                m.content[0].text = m.content[0].text.replace("OLD KEY", "filtered")
            elif m.role == "context_summary":
                m.text = "filtered previous"
        return messages

    a._transform = filter_context
    for _ in range(2):
        seed(a)
        await a.compact()
        body = sums[-1].model_dump_json()
        assert "filtered" in body and "OLD KEY" not in body
    assert "filtered previous" in body and "remember KEY" not in body
    assert "OLD KEY" in a.active_history()[0].content[0].text


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["finite", "continuous", "oversized", "cancel"])
async def test_steering_recheck_bounded_and_accounted(mode):
    a, c, sums = fixture_agent([reply()], window=3000, margin=2600)
    seed(a)
    ids = []

    def listen(e):
        if isinstance(e, CompactionStart):
            ids.append(a.steer("first"))
        elif isinstance(e, MessageCommitted) and e.message.id in ids:
            if (
                mode == "continuous"
                or len(ids) == 1
                or (mode == "cancel" and len(ids) < 3)
            ):
                ids.append(a.steer("large " * 5000 if mode == "oversized" else "next"))
        elif (
            isinstance(e, ContextUsageUpdated)
            and mode == "cancel"
            and len(ids) == 3
            and not a.state.pending_steering
        ):
            a.cancel()

    if mode == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(a.run("task", on_progress=listen), 3)
        r = a.state.last_result
    else:
        r = await asyncio.wait_for(a.run("task", on_progress=listen), 3)
    assert len(sums) == 1
    committed = [m.id for m in r.new_messages if m.id in ids]
    assert committed + [m.id for m in r.pending_steering] == ids
    if mode == "finite":
        assert r.completed and [m.id for m in c.contexts[0].messages[-2:]] == ids
    elif mode == "cancel":
        assert r.stop_reason == "cancelled" and not c.contexts
    else:
        assert r.stop_reason == "context_error" and not c.contexts
        if mode == "continuous":
            assert len(committed) == 3 and len(r.pending_steering) == 1


@pytest.mark.asyncio
async def test_manual_cancel_does_not_cancel_caller_or_revoke_commit():
    a, c, sums = fixture_agent()
    seed(a)
    responses = []

    def cancel_on_event(e):
        if isinstance(e, (CompactionStart, CompactionEnd)):
            responses.append(a.cancel())

    unsubscribe = a.subscribe(cancel_on_event)
    with pytest.raises(asyncio.CancelledError):
        await a.compact()
    assert responses == [True, False] and not a.last_compaction and not sums
    assert asyncio.current_task().cancelling() == 0
    unsubscribe()
    a.subscribe(
        lambda e: responses.append(a.cancel()) if isinstance(e, CompactionEnd) else None
    )
    data = await a.compact()
    await asyncio.sleep(0)
    assert responses[-1] is False and data == a.last_compaction and not a.is_running


@pytest.mark.asyncio
async def test_overflow_can_summarize_latest_complete_batch_without_reexecution():
    a, c, sums = fixture_agent([batch(call()), ContextOverflow("full"), reply()])
    r = await a.run("retain task")
    assert r.completed and r.tool_call_count == 1 and len(c.contexts) == 3
    assert len(sums) == 1 and "tool_call_id" in sums[0].model_dump_json()
    assert "retain task" not in sums[0].model_dump_json()
    assert c.contexts[-1].messages[-1] == r.new_messages[0]
    assert a.last_compaction.reason == "overflow"


@pytest.mark.asyncio
async def test_checkpoint_provenance_and_sibling_fork(tmp_path):
    a, c, sums = fixture_agent()
    m = SessionManager(tmp_path / "home", tmp_path)
    s = AgentSession(a, m, lambda _: MODEL, "unit")
    try:
        seed(a)
        first = await a.compact()
        base = m.head
        seed(a)
        second = await a.compact()
        leaf = m.head
        expected = a.state.messages
        with pytest.raises(SessionError):
            m.compact(first)
        with pytest.raises(SessionError):
            m.append(CompactionEntry(parent_id=leaf, data=first))
        with pytest.raises(SessionError, match="changed"):
            m._commit_compaction(second, base)
        with pytest.raises(SessionError, match="conflicts"):
            m._commit_compaction(
                second.model_copy(update={"id": "invalid", "previous_id": None}), leaf
            )
        with pytest.raises(SessionError, match="Duplicate"):
            m._commit_compaction(second, leaf)
        hidden = a.active_history()[0].id
        with pytest.raises(SessionError, match="previously summarized"):
            m._commit_compaction(
                second.model_copy(
                    update={
                        "id": "revival",
                        "previous_id": second.id,
                        "retained": (hidden,),
                    }
                ),
                leaf,
            )
        assert m.head == leaf and a.state.messages == expected
        s.command("/tree", base)
        seed(a)
        third = await a.compact()
        assert (
            third.previous_id == second.previous_id == first.id
            and third.id != second.id
        )
        s.command("/fork", leaf)
        assert a.last_compaction == second and a.state.messages == expected
        assert [
            n.data.id
            for n in s.manager.branch(s.manager.head)
            if isinstance(n, CompactionEntry)
        ] == [first.id, second.id]
    finally:
        s.close()


@pytest.mark.asyncio
async def test_manual_repeated_external_cancel_waits_for_cleanup():
    a, c, _ = fixture_agent()
    seed(a)
    started, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def slow(*args):
        started.set()
        try:
            await asyncio.Future()
        finally:
            cleaning.set()
            await release.wait()

    c.complete = slow
    async with asyncio.timeout(3):
        task = asyncio.create_task(a.compact())
        await started.wait()
        task.cancel()
        await cleaning.wait()
        task.cancel()
        await asyncio.sleep(0)
        assert a.is_running and not task.done() and not a.cancel()
        with pytest.raises(AgentBusyError):
            await a.compact()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not a.is_running and not a.last_compaction


@pytest.mark.asyncio
async def test_filtered_out_task_blocks_threshold_fallback():
    a, c, sums = fixture_agent([reply()], window=3000, margin=2600)
    seed(a)

    async def remove_task(messages):
        return messages[:-1]

    a._transform = remove_task
    result = await a.run("do not omit")
    assert result.stop_reason == "context_error" and not c.contexts and not sums
