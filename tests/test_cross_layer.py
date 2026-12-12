"""Contracts between session ownership, agent state and model transport."""

import hashlib
import json

import httpx
import pytest
from pydantic import ValidationError

from agent_harness.agent import AgentConfig
from agent_harness.agent.progress import CompactionEnd, CompactionStart
from agent_harness.cli.main import launch, parse_args
from agent_harness.config import AppConfig
from agent_harness.core.messages import (
    AssistantMessage,
    ProviderMessageData,
    TextBlock,
    ToolResultMessage,
)
from agent_harness.llm.adapters import openai_responses as responses
from agent_harness.llm.client import ModelClient
from agent_harness.llm.errors import ModelCompatibilityError
from agent_harness.llm.types import ModelContext, ProviderConfig, RequestOptions
from agent_harness.session import AgentSession, SessionError, SessionManager
from agent_harness.session.entries import MessageEntry, Name
from agent_harness.tools import ToolRegistry
from tests.test_agent_runtime import batch, call, reply, setup
from tests.test_context_management import fixture_agent, seed
from tests.test_effective_history import user
from tests.test_model_config import TOML
from tests.test_session import MODEL, attach


def client(protocol="openai-responses"):
    provider = ProviderConfig(
        id=MODEL.provider,
        api_protocol=protocol,
        base_url="https://unit.invalid/v1",
        api_key_env="HARNESS_UNIT_KEY",
    )
    return ModelClient(
        AppConfig(providers={provider.id: provider}, models={"unit": MODEL})
    )


@pytest.mark.asyncio
async def test_bound_manager_blocks_direct_mutation_and_preserves_runtime(tmp_path):
    s, c = attach(tmp_path, [reply(), reply()])
    m = s.manager
    try:
        await s.agent.run("one")
        before = m.log.path.read_bytes()
        for write in (
            lambda: m.commit(user("external")),
            lambda: m.prompt(None),
            lambda: m.model("rogue", MODEL),
            lambda: m.start("rogue"),
            lambda: m.tool_start("rogue", 1, "call"),
            lambda: m.end("rogue", "cancelled"),
            lambda: m.append(Name(name="rogue")),
            lambda: m.append(
                MessageEntry(
                    parent_id=m.head, message=user("external"), run_id=None, turn=0
                )
            ),
        ):
            with pytest.raises(SessionError):
                write()
        assert before == m.log.path.read_bytes() and not m.log.frozen
        s.command("/name", "ok")
        s.change_model("other")
        s.agent.set_system_prompt("prompt")
        await s.agent.run("two")
        expected = s.agent.state.messages
        assert (
            expected == s.agent.active_history()
            and expected[:-1] == c.contexts[-1].messages
        )
    finally:
        s.close()
    restored, _ = attach(tmp_path, [], sid=m.id)
    try:
        assert restored.agent.state.messages == expected
        assert restored.manager.name == "ok" and restored.alias == "other"
    finally:
        restored.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["fsync", "close", "truncate"])
async def test_unusable_storage_blocks_requests_and_mutations(
    tmp_path, monkeypatch, failure
):
    a, c, sums = fixture_agent([reply()])
    m = SessionManager(tmp_path, tmp_path)
    s = AgentSession(a, m, lambda _: MODEL, "unit")
    try:
        seed(a)
        if failure == "fsync":
            with monkeypatch.context() as patch:

                def fail(fd):
                    raise OSError("disk")

                patch.setattr("os.fsync", fail)
                with pytest.raises(SessionError):
                    a.append_message(user("uncertain"))
        elif failure == "close":
            s.close()
        else:
            m.log.path.write_bytes(m.log.path.read_bytes()[:-1])
        before = m.log.path.read_bytes()
        state = a.state
        with pytest.raises(SessionError):
            await a.compact()
        with pytest.raises(SessionError):
            await a.run("blocked")
        with pytest.raises(SessionError):
            a.set_system_prompt("blocked")
        with pytest.raises(SessionError):
            a.append_message(user("blocked"))
        with pytest.raises(SessionError):
            a.recover_interrupted_run()
        assert not c.contexts and not sums and a.state == state
        assert m.log.path.read_bytes() == before
    finally:
        s.close()


@pytest.mark.asyncio
async def test_storage_rechecked_after_compaction_start(tmp_path):
    a, c, sums = fixture_agent()
    m = SessionManager(tmp_path, tmp_path)
    s = AgentSession(a, m, lambda _: MODEL, "unit")
    try:
        seed(a)

        def freeze(event):
            if isinstance(event, CompactionStart):
                m.log.frozen = True

        a.subscribe(freeze)
        with pytest.raises(SessionError):
            await a.compact()
        assert not sums and not a.is_running
    finally:
        s.close()


@pytest.mark.asyncio
async def test_invalid_model_change_is_atomic_and_cli_preflight_is_local(
    tmp_path, monkeypatch, capsys
):
    a, c = setup([])
    a.set_config(
        AgentConfig(model=MODEL, request_options=RequestOptions(max_tokens=100))
    )
    bad = MODEL.model_copy(update={"max_output_tokens": 50})
    m = SessionManager(tmp_path, tmp_path)
    s = AgentSession(a, m, lambda alias: bad if alias == "bad" else MODEL, "unit")
    try:
        before = m.log.path.read_bytes()
        with pytest.raises(ModelCompatibilityError, match="max_output_tokens"):
            s.change_model("bad")
        assert (
            s.alias == "unit" and m.log.path.read_bytes() == before and not c.contexts
        )
    finally:
        s.close()
    config = tmp_path / "test.toml"
    config.write_text(
        TOML.replace('id="real-model"', 'id="real-model"\nmax_output_tokens=50'),
        encoding="utf8",
    )
    monkeypatch.setenv("HARNESS_TEST_KEY", "synthetic-only")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("pathlib.Path.home", classmethod(lambda cls: tmp_path))
    args = parse_args(["run", "--config", str(config), "--max-tokens", "100", "hello"])
    assert await launch(args) == 2
    err = capsys.readouterr().err
    assert "max_output_tokens" in err and "synthetic-only" not in err
    assert not (tmp_path / ".agent-harness").exists()


def test_options_checked_before_config_or_tools_are_installed():
    a, _ = setup([])
    before = a._config
    with pytest.raises(ModelCompatibilityError, match="max_tokens"):
        a.set_config(
            AgentConfig(
                model=MODEL.model_copy(update={"max_output_tokens": 1}),
                request_options=RequestOptions(max_tokens=2),
            )
        )
    assert a._config == before
    a.set_config(
        AgentConfig(model=MODEL, request_options=RequestOptions(tool_choice="auto"))
    )
    with pytest.raises(ModelCompatibilityError, match="tool_choice"):
        a.set_active_tools(ToolRegistry().select([]))
    assert a._tools.contains("multiply")
    sol = MODEL.model_copy(update={"id": "gpt-6.2-sol"})
    cli = client()
    cli.config.providers[MODEL.provider].base_url = "https://api.openai.com/v1"
    with pytest.raises(ModelCompatibilityError, match="temperature"):
        cli.preflight(sol, RequestOptions(temperature=0.5), has_tools=False)


@pytest.mark.asyncio
async def test_dynamic_tool_history_rejected_before_submission(tmp_path):
    async def transform(messages):
        return [
            batch(call("x")),
            ToolResultMessage(tool_call_id="x", tool_name="multiply", content=[]),
            *messages,
        ]

    a, _ = setup([], tools=(), transform_context=transform)
    a._client = client()
    a.set_model(MODEL.model_copy(update={"supports_tools": False}))
    r = await a.run("test")
    assert r.stop_reason == "configuration_error" and r.model_call_count == 0
    assert "does not support tools" in r.error_message and r.usage is None


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["openai-responses", "openai-completions"])
async def test_submission_counts_exclude_local_failures_include_server_errors(
    protocol, monkeypatch
):
    monkeypatch.delenv("HARNESS_UNIT_KEY", raising=False)
    monkeypatch.delenv("OPENAI_CUSTOM_HEADERS", raising=False)
    a, _, _ = fixture_agent()
    a._client = client(protocol)
    seed(a)
    events = []
    a.subscribe(events.append)
    from agent_harness.agent.errors import AgentContextError

    with pytest.raises(AgentContextError):
        await a.compact()
    assert [e.model_calls for e in events if isinstance(e, CompactionEnd)] == [0]
    r = await a.run("blocked")
    assert (
        r.model_attempt_count == 1
        and r.model_call_count == 0
        and "credential" in r.error_message
    )
    monkeypatch.setenv("HARNESS_UNIT_KEY", "fake")
    requests = []

    def reject(request):
        requests.append(request)
        return httpx.Response(401, json={"error": {"message": "secret server text"}})

    transport = httpx.MockTransport(reject)
    monkeypatch.setattr(httpx.AsyncClient, "_transport_for_url", lambda *_: transport)
    r = await a.run("rejected")
    assert r.stop_reason == "model_error" and r.model_call_count == len(requests) == 1
    assert r.model_attempt_count == 1
    assert "secret server text" not in r.error_message


@pytest.mark.parametrize("number", [float("nan"), float("inf"), float("-inf")])
@pytest.mark.parametrize("serialized", [True, False])
def test_nested_provider_numbers_rejected(number, serialized):
    value = dict(
        provider="test",
        model="unit",
        endpoint="local",
        protocol="openai-responses",
        prefix_digest="d",
        items=[{"inner": [{"more": [number]}]}],
    )
    data = {"role": "assistant", "content": [], "provider_data": value}
    with pytest.raises(ValidationError):
        if serialized:
            AssistantMessage.model_validate_json(json.dumps(data))
        else:
            AssistantMessage.model_validate(data)


def test_incremental_prefix_compatible_and_linear(monkeypatch):
    provider = client().config.providers[MODEL.provider]
    messages = []
    items = []

    def old_digest():
        return hashlib.sha256(
            json.dumps(
                items, sort_keys=True, ensure_ascii=True, separators=(",", ":")
            ).encode()
        ).hexdigest()

    for i in range(80):
        text = f"中文 🙂 {i} " + chr(10)
        messages.append(user(text))
        items.append(dict(content=text, role="user"))
        output = [
            dict(
                type="reasoning", encrypted_content="opaque", extra=[True, None, 1.25]
            ),
            dict(
                type="message",
                role="assistant",
                content=[dict(type="output_text", text=text)],
            ),
        ]
        msg = reply(TextBlock(text=text))
        msg.provider_data = ProviderMessageData(
            provider=provider.id,
            protocol=provider.api_protocol,
            model=MODEL.id,
            endpoint=provider.base_url,
            prefix_digest=old_digest(),
            items=output,
        )
        messages.append(msg)
        items.extend(output)
    expected = old_digest()
    ctx = ModelContext(messages=messages)
    calls = []
    dumps = json.dumps

    def observed(value, **kwargs):
        calls.append(value)
        return dumps(value, **kwargs)

    monkeypatch.setattr(responses.json, "dumps", observed)
    req, actual = responses._build_request(MODEL, provider, ctx, RequestOptions())
    assert actual == expected and req["input"] == items
    assert len(calls) == len(items) and all(isinstance(x, dict) for x in calls)
    ctx.messages[0].content[0].text = "changed"
    req = responses.request_for(MODEL, provider, ctx, RequestOptions())
    assert all(item.get("type") != "reasoning" for item in req["input"])


@pytest.mark.asyncio
async def test_resume_incompatible_history_leaves_active_session_unchanged(tmp_path):
    previous, _ = attach(tmp_path, [batch(call("saved")), reply()])
    await previous.agent.run("previous")
    sid = previous.manager.id
    previous.close()
    a, _ = setup([], tools=())
    restricted = MODEL.model_copy(update={"supports_tools": False})
    m = SessionManager(tmp_path / "home", tmp_path)
    s = AgentSession(a, m, lambda _: restricted, "unit")
    try:
        head = m.head
        other = SessionManager(m.home, tmp_path, session_id=sid)
        before = other.log.path.read_bytes()
        with pytest.raises(ModelCompatibilityError, match="support tools"):
            s.switch(other)
        assert other.log.closed and other.log.path.read_bytes() == before
        assert s.manager is m and m.head == head and not a.state.messages
    finally:
        s.close()


@pytest.mark.asyncio
async def test_storage_failure_before_handler_blocks_dispatch(tmp_path):
    from agent_harness.agent.progress import ToolCallStart
    from agent_harness.tools import tool

    invoked = []

    @tool
    def work() -> int:
        invoked.append(True)
        return 1

    s, _ = attach(tmp_path, [batch(call("operation", "work", {}))], tools=(work,))

    def freeze(event):
        if isinstance(event, ToolCallStart):
            s.manager.log.frozen = True

    try:
        with pytest.raises(SessionError):
            await s.agent.run("test", on_progress=freeze)
        assert not invoked and s.agent.state.last_result.tool_call_count == 0
        assert s.agent.interrupted_batch.unstarted_call_ids == ("operation",)
    finally:
        s.close()


@pytest.mark.asyncio
async def test_checkpoint_summary_and_main_share_attempt_counts():
    a, c, sums = fixture_agent([reply()], window=3000, margin=2600)
    seed(a)
    r = await a.run("current")
    assert r.completed and r.summary_calls == len(sums) == 1
    assert r.model_attempt_count == r.model_call_count == 2
