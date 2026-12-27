"""Phase 15.5. No network, provider secrets or private session required."""

import ast
import importlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_harness.agent.errors import AgentContextError
from agent_harness.agent.management import estimate
from agent_harness.config import AppConfig, load_config
from agent_harness.core.messages import TextBlock, ToolResultMessage
from agent_harness.llm.catalog import resolve_model
from agent_harness.llm.errors import ModelAccessError, service_error
from agent_harness.llm.types import (
    ContextPolicy,
    ModelConfig,
    ModelContext,
    RequestOptions,
)
from tests.test_cli import controller
from tests.test_context_management import fixture_agent, seed
from tests.test_effective_history import user
from tests.test_model_stream import Body, chunk
from tests.test_model_stream import tool as chat_call
from tests.test_openai_responses import call, reasoning, terminal
from tests.test_phase15 import (
    configuration,
    events,
    redacted,
    sse,
    start,
    think,
    twice,
    use,
)
from tests.test_phase15 import wire as wire


def test_example_defaults_and_actual_working_budget():
    for path in ("config.example.toml", "examples/providers.toml"):
        app = load_config(Path(path))
        m = app.select_model()
        p = app.providers[m.provider]
        assert m.id == "gpt-6.2-sol" and p.api_protocol == "openai-responses"
        u = estimate(
            ModelContext(messages=[]), m, app.request_options, app.context, provider=p
        )
        assert (u.window, u.reserve, u.hard, u.threshold) == (
            500000,
            25000,
            475000,
            450000,
        )
        assert (u.input_limit, u.output_limit) == (922000, 128000)
        u = estimate(
            ModelContext(messages=[]),
            m,
            RequestOptions(max_tokens=90000),
            ContextPolicy(),
        )
        assert u.threshold == u.hard == 410000


def test_catalog_scope_and_override():
    app = load_config(Path("config.example.toml"))
    default = app.select_model()
    m = ModelConfig(id=default.id, provider=default.provider)
    p = app.providers[m.provider]
    for change in (
        {"base_url": "https://api.openai.com.invalid/v1"},
        {"base_url": "https://api.openai.com/v1/proxy"},
        {"api_protocol": "anthropic-messages"},
        {"id": "other"},
    ):
        assert resolve_model(m, p.model_copy(update=change)) == m
    assert (
        resolve_model(m.model_copy(update={"id": "custom"}), p).context_window is None
    )
    local = resolve_model(
        m.model_copy(
            update={
                "context_window": 10000,
                "max_input_tokens": 6000,
                "max_output_tokens": 800,
            }
        ),
        p,
    )
    u = estimate(
        ModelContext(messages=[]), local, None, ContextPolicy(safety_margin=200)
    )
    assert (u.reserve, u.hard, u.threshold) == (800, 6000, 5800)
    assert local.auto_compact_percent is None
    only_input = m.model_copy(update={"max_input_tokens": 2000})
    u = estimate(ModelContext(messages=[]), only_input, None, ContextPolicy())
    assert u.window is None and u.hard == 2000 and u.threshold == 1750


@pytest.mark.asyncio
async def test_summary_selection_and_capacity():
    cfg = configuration()
    with pytest.raises(ValueError, match="summary model"):
        AppConfig(
            models=cfg.models,
            providers=cfg.providers,
            context=ContextPolicy(summary_model="unknown"),
        )
    a, c, requests = fixture_agent(window=5000)
    c.config = cfg
    seed(a)
    policy = a._config.context.model_copy(update={"summary_model": "r"})
    a.set_config(a._config.model_copy(update={"context": policy}))
    cfg.models["r"].max_input_tokens = 1
    with pytest.raises(AgentContextError, match="Summary input exceeds"):
        await a.compact()
    assert not requests and not a.last_compaction
    cfg.models["r"].max_input_tokens = 4000
    data = await a.compact()
    assert (
        data.provider == "r" and len(requests) == 1 and a._config.model.provider != "r"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["c", "r", "a"])
async def test_estimate_only_actual_private_replay(wire, key):
    client, q, _ = wire
    m = client.config.models[key]
    p = client.config.providers[key]
    ctx = ModelContext(messages=[user("question")], tools=[twice.definition])
    if key == "a":
        pytest.importorskip("anthropic")
        q.append(sse(events([think, redacted, use()], "tool_use")))
        tc, name = "t1", "twice"
    elif key == "c":
        q.append(
            Body(
                [
                    chunk({"reasoning_content": "PRIVATE" * 2000}),
                    chunk(chat_call(0, '{"n":2}', "twice", "tc"), "tool_calls"),
                ]
            )
        )
        tc, name = "tc", "twice"
    else:
        q.append(Body([terminal([reasoning, call(1)])]))
        tc, name = "call1", "f"
    msg = await client.complete(m, ctx)
    ctx.messages.extend(
        [
            msg,
            ToolResultMessage(
                tool_call_id=tc, tool_name=name, content=[TextBlock(text="4")]
            ),
        ]
    )

    def cost(model=m):
        return estimate(ctx, model, None, ContextPolicy(), provider=p)

    u = cost()
    assert u.protocol == p.api_protocol and u.tools > 0 and u.tool_results > 0
    assert u.opaque_items == {"a": 2, "r": 1, "c": 0}[key]
    if key != "r":
        assert u.reasoning > 0
    if key == "c":
        assert u.reasoning > 1000
    assert "PRIVATE" not in repr(u)
    for fields in (dict(id="other"), dict(reasoning_replay="never")):
        v = cost(m.model_copy(update=fields))
        assert v.opaque_items == v.reasoning == 0
    ctx.messages[0] = user("different")
    assert cost().opaque_items == cost().reasoning == 0


@pytest.mark.asyncio
async def test_agent_diagnostics_do_not_echo_provider_body(wire, tmp_path):
    client, q, _ = wire
    session = start(tmp_path, client, "c")
    try:
        for code, hint in [
            (429, "rate limit"),
            (404, "Endpoint"),
            (503, "unavailable"),
            (401, "authentication"),
        ]:
            q.append(code)
            r = await session.agent.run("test")
            assert (
                r.stop_reason == "model_error"
                and hint in r.error_message
                and "secret-marker" not in r.error_message
            )
    finally:
        session.close()


def test_safe_error_classification():
    for code, marker, expected in [
        (429, "insufficient_quota", "quota"),
        (403, "FreeQuotaExpired", "quota"),
        (404, "model_not_found", "model"),
        (504, "", "timeout"),
    ]:
        err = service_error(
            SimpleNamespace(status_code=code, code=marker, body="SECRET")
        )
        assert err.kind == expected and "SECRET" not in str(err)
    assert isinstance(service_error(SimpleNamespace(status_code=403)), ModelAccessError)


@pytest.mark.asyncio
async def test_cli_and_passive_transform_guard():
    a, _, _ = fixture_agent(window=5000)
    cli, lines = controller(a)
    await cli._context_command("/context", "")
    assert (
        "hard=4900" in lines[-1]
        and "reserve=100" in lines[-1]
        and "last_run(in/out)" in lines[-1]
    )

    async def forbidden(*args):
        pytest.fail("passive refresh must not run application code")

    a._transform = forbidden
    assert await a.preview_context_usage() is None


@pytest.mark.asyncio
async def test_tui_updates_budget_on_switch_and_run():
    pytest.importorskip("textual")
    from tests.test_tui import app_for, send, text, visible

    a, _, _ = fixture_agent([text("reply")], window=5000)
    models = {
        "unit": a._config.model,
        "sol": load_config(Path("config.example.toml")).select_model(),
    }
    app = app_for(a, models=models, select=models.__getitem__)
    async with app.run_test(size=(106, 32)) as pilot:
        assert "4.9K" in app.usage
        await send(app, pilot, "/model sol")
        assert "475K" in app.usage
        before = app.usage
        await send(app, pilot, "hello project")
        assert app.usage != before and "475K" in app.usage
        await send(app, pilot, "/context")

        assert "自动压缩阈值 450000" in visible(app) and "上次 Run" in visible(app)


def test_live_example_imports_without_network():
    importlib.import_module("examples.context_acceptance")
    for path in Path("examples").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text("utf-8-sig"))):
            if (
                isinstance(node, ast.ImportFrom)
                and node.module
                and node.module.startswith("agent_harness.llm")
            ):
                module = importlib.import_module(node.module)
                for alias in node.names:
                    assert hasattr(module, alias.name), (path, alias.name)


@pytest.mark.asyncio
async def test_sol_full_scale_threshold_and_protected_input():
    from tests.test_agent_runtime import reply

    sol = load_config(Path("config.example.toml")).select_model()
    a, client, summaries = fixture_agent([reply(), reply()])
    a.set_model(sol)
    a.append_message(user("a" * 1_792_000))
    a.append_message(reply())
    assert 448000 < (await a.context_usage()).total < 450000
    assert (await a.run("first")).completed and not summaries
    a.append_message(user("b" * 12000))
    a.append_message(reply())
    assert 450000 < (await a.context_usage()).total < 475000
    r = await a.run("second")
    assert r.completed and r.compaction_successes == len(summaries) == 1
    assert a.last_compaction.reason == "threshold"
    assert len(client.contexts) == 2

    a, client, summaries = fixture_agent()
    a.set_model(sol)
    r = await a.run("c" * 1_900_000)
    assert r.stop_reason == "context_error" and not client.contexts and not summaries


@pytest.mark.asyncio
async def test_no_request_if_only_input_limit_is_known(wire, tmp_path):
    client, _, sent = wire
    client.config.models["r"].max_input_tokens = 100
    session = start(tmp_path, client, "r")
    try:
        r = await session.agent.run("current" * 100)
        assert r.stop_reason == "context_error" and not sent
    finally:
        session.close()
