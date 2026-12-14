"""Tool selection, search and per-request boundaries with no optional SDK."""

import json
from dataclasses import replace
from pathlib import Path

import pytest
from pydantic import ValidationError

from agent_harness.config import load_config
from agent_harness.core.estimation import estimate_tool
from agent_harness.core.messages import TextBlock
from agent_harness.llm.adapters.openai_completions import _request
from agent_harness.llm.adapters.openai_responses import request_for
from agent_harness.llm.errors import ModelCompatibilityError
from agent_harness.llm.types import RequestOptions
from agent_harness.tools import (
    ActiveToolSet,
    ExposurePolicy,
    ToolContext,
    ToolExecutor,
    ToolRegistry,
    tool,
)
from agent_harness.tools.errors import ToolDefinitionError, ToolRegistrationError
from tests.test_agent_runtime import batch, call, multiply, reply, setup

DEFER = multiply.with_exposure("deferred")
SEARCH = "search_tools"
ROOT = Path(__file__).resolve().parents[1]


def search(id="s", query="multiply", **kw):
    return call(id, SEARCH, dict(query=query, **kw))


def end():
    return reply(TextBlock(text="done"))


def names(ctx):
    return [t.name for t in ctx.tools]


def results(r):
    return [x for x in r.new_messages if hasattr(x, "message")]


def data(r, i=0):
    return json.loads(results(r)[i].message.content[0].text)


def configure(agent, choice=None, **policy):
    agent.set_config(
        agent._config.model_copy(
            update={
                "request_options": RequestOptions(tool_choice=choice),
                "tool_exposure": ExposurePolicy(**policy),
            }
        )
    )


def item(name, description="Search inventory records"):
    @tool(name=name, description=description, exposure="deferred")
    def lookup():
        return "ok"

    return lookup


def test_config_and_registry(tmp_path):
    reg = ToolRegistry()
    reg.register(multiply)
    selected = reg.select(["multiply"], exposure={"multiply": "hidden"})
    assert selected.contains("multiply") and len(selected.get_definitions()) == 1
    assert (
        selected.catalog()[0].exposure == "hidden"
        and reg.get("multiply").exposure == "direct"
    )
    with pytest.raises(ToolRegistrationError):
        reg.select([], exposure={"invalid": "deferred"})
    with pytest.raises(ToolDefinitionError):
        multiply.with_exposure("other")
    with pytest.raises(ModelCompatibilityError):
        setup([], tools=[item(SEARCH)])
    with pytest.raises(ModelCompatibilityError):
        setup([], tools=[item("load_skill")])
    for kw in (
        {"search_max_limit": 11},
        {"search_default_limit": 6, "search_max_limit": 2},
        {"max_deferred_schema_tokens": -1},
        {"enabled": False},
    ):
        with pytest.raises(ValidationError):
            ExposurePolicy(**kw)
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        (ROOT / "config.example.toml").read_text(encoding="utf8")
        + "\n[tool_exposure]\nsearch_default_limit=2\n",
        encoding="utf8",
    )
    assert load_config(cfg).tool_exposure.search_default_limit == 2


@pytest.mark.asyncio
async def test_direct_hidden_and_sdk():
    hidden = multiply.with_exposure("hidden")
    for tools, expected in [([], []), ([multiply], ["multiply"]), ([hidden], [])]:
        a, c = setup([batch(call()), end()], tools=tools)
        outcome = await a.run("go")
        assert names(c.contexts[0]) == expected and results(outcome)[
            0
        ].message.is_error == (not expected)
        assert "search_tools" not in c.contexts[0].model_dump_json()
    assert not (
        await ToolExecutor().execute(
            call(), ActiveToolSet([hidden]), ToolContext(Path.cwd())
        )
    ).is_error
    a, _ = setup([], tools=[DEFER])
    with pytest.raises(ModelCompatibilityError):
        a.set_model(a._config.model.model_copy(update={"supports_tools": False}))


@pytest.mark.asyncio
async def test_same_batch_immutable_and_next_run():
    a, c = setup(
        [
            batch(search(), call("guess")),
            batch(call("real")),
            end(),
            batch(call("old")),
            end(),
        ],
        tools=[DEFER],
    )
    r = await a.run("go")
    assert [names(x) for x in c.contexts] == [
        [SEARCH],
        [SEARCH, "multiply"],
        [SEARCH, "multiply"],
    ]
    assert results(r)[1].details["error_code"] == "tool_not_available"
    assert results(r)[2].message.content[0].text == "6"
    assert (
        not a.exposure_status.loaded
        and not a.exposure_status.schema_tokens
        and a.exposure_status.request_count == 2
    )
    assert a.tool_catalog()[0].exposure == "deferred"
    r = await a.run("again")
    assert names(c.contexts[3]) == [SEARCH] and results(r)[0].message.is_error


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "args",
    [
        {},
        {"query": " "},
        {"query": "x" * 257},
        {"query": 12},
        {"query": "x", "limit": False},
        {"query": "x", "limit": 11},
        {"query": "x", "extra": 1},
    ],
)
async def test_invalid_search(args):
    a, c = setup([batch(call("s", SEARCH, args)), end()], tools=[DEFER])
    r = await a.run("x")
    assert results(r)[0].details["error_code"] == "invalid_arguments" and names(
        c.contexts[1]
    ) == [SEARCH]


@pytest.mark.asyncio
async def test_ranking_limits_and_exclusions():
    redacted = item("secret").with_exposure("hidden")
    original = replace(
        item("mcp__work__fetch_1"),
        source="mcp",
        server_name="work",
        original_name="fetch:item",
    )
    unavailable = replace(item("revoked"), available=lambda: False)
    a, c = setup(
        [
            batch(
                search("x", "secret"),
                search("y", "revoked"),
                search("z", "fetch:item"),
                search("a", "mcp work"),
                search("r", "inventory", limit=10),
            ),
            end(),
        ],
        tools=[
            redacted,
            unavailable,
            original,
            *[
                item(f"entry_{i:02}", "inventory " + "x" * 2048)
                for i in reversed(range(15))
            ],
        ],
    )
    r = await a.run("test")
    assert data(r)["matched"] == data(r, 1)["matched"] == 0
    assert data(r, 2)["scheduled_tools"][0]["name"] == "mcp__work__fetch_1"
    assert data(r, 3)["already_scheduled"] == ["mcp__work__fetch_1"]
    rows = data(r, 4)["scheduled_tools"]
    assert len(rows) == 10 and [x["name"] for x in rows] == sorted(
        x["name"] for x in rows
    )
    assert max(len(x["description"]) for x in rows) <= 160
    assert "secret" not in names(c.contexts[-1]) and "revoked" not in names(
        c.contexts[-1]
    )


@pytest.mark.asyncio
async def test_quota_dedup_and_unknown_window():
    a, c = setup(
        [
            batch(search(), search("again"), search("b", "inventory")),
            batch(search("more")),
            end(),
        ],
        tools=[DEFER, item("find")],
    )
    configure(a, max_deferred_tools_per_run=1)
    assert (await a.context_usage()).window is None
    observed = []
    a.subscribe(lambda _: observed.append(a.exposure_status))
    r = await a.run("go")
    assert data(r, 1)["already_scheduled"] == ["multiply"]
    assert data(r, 2)["not_loaded"][0]["reason"] == "count_limit"
    assert data(r, 3)["already_loaded"] == ["multiply"]
    assert max(x.schema_tokens for x in observed) == estimate_tool(DEFER.definition)
    assert names(c.contexts[-1]) == [SEARCH, "multiply"]
    a, c = setup(
        [batch(search("x", "inventory")), end()],
        tools=[item("big", "inventory " + "large " * 4000), item("small")],
    )
    configure(a, max_deferred_schema_tokens=200)
    r = await a.run("go")
    assert data(r)["not_loaded"] == [dict(name="big", reason="schema_budget")]
    assert names(c.contexts[-1]) == [SEARCH, "small"]


def wire(ctx, opts, alias):
    config = load_config(ROOT / "config.example.toml")
    model = config.select_model(alias)
    build = request_for if alias == "sol" else _request
    return build(model, config.providers[model.provider], ctx, opts)


@pytest.mark.asyncio
@pytest.mark.parametrize("alias", ["official", "sol"])
@pytest.mark.parametrize(
    "choice",
    [
        "auto",
        "none",
        {"type": "required"},
        {"type": "function", "name": "multiply"},
        {"type": "function", "name": "local"},
    ],
)
async def test_wire_and_boundary(alias, choice):
    local = item("local").with_exposure("direct")
    a, c = setup(
        [
            batch(search(), call("m"), call("l", "local", {})),
            batch(call("t")),
            end(),
            end(),
        ],
        tools=[local, DEFER],
    )
    configure(a, choice)
    options = a._config.request_options
    r = await a.run("go")
    await a.run("new")
    requests = [wire(ctx, options, alias) for ctx in c.contexts]

    def sent(req):
        return [t.get("function", t)["name"] for t in req["tools"]]

    searching = choice in ("auto", {"type": "required"})
    forced = isinstance(choice, dict) and choice.get("name")
    first = ["local"] + (
        [SEARCH] if searching else ["multiply"] if forced == "multiply" else []
    )
    assert sent(requests[0]) == sent(requests[-1]) == first
    assert sent(requests[1]) == first + (["multiply"] if searching else [])
    assert [x.message.is_error for x in results(r)] == [
        not searching,
        forced != "multiply",
        not (searching or forced == "local"),
        not (searching or forced == "multiply"),
    ]
    if forced:
        selected = requests[0]["tool_choice"]
        assert selected.get("function", selected)["name"] == forced
    elif isinstance(choice, dict):
        assert requests[0]["tool_choice"] == "required"
    else:
        assert requests[0]["tool_choice"] == choice
    history = requests[-1]["input" if alias == "sol" else "messages"]
    assert "multiply" in str(history) and (
        "function_call_output" if alias == "sol" else "tool_call_id"
    ) in str(history)


@pytest.mark.parametrize(
    "tools",
    [
        [],
        [multiply.with_exposure("hidden")],
        [DEFER],
        [replace(DEFER, available=lambda: False)],
    ],
)
def test_forced_must_be_eligible(tools):
    a, _ = setup([], tools=tools)
    with pytest.raises(ModelCompatibilityError):
        configure(
            a, {"type": "function", "name": "multiply"}, max_deferred_schema_tokens=0
        )
