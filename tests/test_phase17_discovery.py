"""Independent retrieval cases. No model, dataset or vendor-specific names."""

from dataclasses import replace

import pytest

from agent_harness.tools import ActiveToolSet, Tool
from agent_harness.tools.errors import ToolDefinitionError
from agent_harness.tools.search import SearchIndex, schema_terms, terms
from tests.test_agent_runtime import batch, setup
from tests.test_tool_exposure import data, end, item, names, search


def index(*tools):
    return SearchIndex(ActiveToolSet(tools).catalog())


def test_metadata_is_bounded_and_wire_invariant():
    async def run(**kwargs):
        return "ok"

    schema = {
        "type": "object",
        "properties": {
            "regionCode": {
                "type": "string",
                "description": "delivery destination",
                "default": "neverindex",
                "enum": ["privatevalue"],
            }
        },
    }
    base = Tool.from_schema(
        name="GetParcelDetails",
        description="Inspect shipment",
        handler=run,
        parameters=schema,
    ).with_exposure("deferred")
    tool = base.with_search_aliases("包裹追踪", "logistics")
    assert tool.definition == base.definition and tool.handler is base.handler
    with pytest.raises(ToolDefinitionError):
        base.with_search_aliases(*(["x"] * 9))
    engine = index(tool)
    for query in [
        "GetParcelDetails",
        "get-parcel detail",
        "GET_PARCEL",
        "shipment",
        "region code",
        "destination",
        "查询包裹",
        "logistics",
        "retrieve parcel",
    ]:
        assert [i.name for i in engine.rank(query, 1)] == ["GetParcelDetails"]
    for query in ["neverindex", "privatevalue", "get missingword", "..."]:
        assert not engine.rank(query, 10)
    assert list(terms("ReadXMLFile_v2.categories")) == [
        "read",
        "xml",
        "file",
        "v2",
        "category",
    ]
    loop = {"type": "object"}
    loop["properties"] = {
        "self": loop,
        **{f"param{i}": {"description": "a" * 200} for i in range(60)},
    }
    fields, desc = schema_terms(loop)
    assert len(fields.split()) <= 32 and len(desc) <= 2048 and "param59" not in fields


@pytest.mark.parametrize("size", [20, 100, 500])
def test_index_order_and_revision_isolation(size):
    tools = [item(f"list_records_{i:03}", "stored record") for i in range(size)]
    a = index(*tools)
    b = index(*reversed(tools))
    assert (
        [i.name for i in a.rank("list records", 5)]
        == [i.name for i in b.rank("list records", 5)]
        == [f"list_records_{i:03}" for i in range(5)]
    )
    assert not a.rank("revised", 5)
    assert (
        len(index(item("list_records_000", "revised shipping")).rank("revised", 5)) == 1
    )
    assert not index(
        tools[0].with_exposure("hidden"), replace(tools[1], available=lambda: False)
    ).rank("records", 5)


@pytest.mark.asyncio
async def test_fresh_results_and_availability_are_run_local():
    enabled = True
    tools = [
        item("alpha"),
        item("bravo"),
        replace(item("charlie"), available=lambda: enabled),
    ]
    a, c = setup(
        [
            batch(search("a", "inventory", limit=1), search("b", "inventory", limit=1)),
            batch(search("c", "inventory", limit=1)),
            end(),
        ],
        tools=tools,
    )
    r = await a.run("check")
    assert [data(r, i)["scheduled_tools"][0]["name"] for i in range(3)] == [
        "alpha",
        "bravo",
        "charlie",
    ]
    assert names(c.contexts[1]) == ["search_tools", "alpha", "bravo"]
    assert names(c.contexts[2]) == ["search_tools", "alpha", "bravo", "charlie"]
    c.steps.extend([batch(search("e", "charlie")), end()])
    enabled = False
    r = await a.run("new")
    assert data(r)["status"] == "no_match"
    assert names(c.contexts[-1]) == ["search_tools"]


def test_scoped_match_avoids_partial_operations():
    tools = [
        replace(
            item(f"mcp__store__{n}"), source="mcp", server_name="store", original_name=n
        )
        for n in ("removeItem", "removeCart", "listItems")
    ]
    idx = index(*tools)
    assert [r.original_name for r in idx.rank("Store remove items", 5)] == [
        "removeItem"
    ]
    assert not idx.rank("store remove unknown", 5)


@pytest.mark.asyncio
async def test_changed_availability_invalidates_same_run_index():
    from types import SimpleNamespace

    from agent_harness.tools.exposure import RunExposure

    enabled = True
    tool = replace(item("stock_count"), available=lambda: enabled)
    exposure = RunExposure(ActiveToolSet([tool, item("unrelated", "other")]))
    context = SimpleNamespace(call_id="1")
    for enabled in [True, False, True]:
        response = await exposure._search("stock_count", context)
        assert ("stock_count" in response) == enabled
    exposure.clear()
    assert exposure._index is None
