from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("mcp.types")
import mcp.types as t

from agent_harness.mcp import MCPError, ServerConfig, catalog
from agent_harness.mcp.adapter import MAX_TEXT, convert_result, exposed_name
from agent_harness.mcp.connection import Connection, State
from agent_harness.tools.errors import ToolUncertainError, ToolValidationError

CFG = ServerConfig(transport="stdio", command="python")


def test_names():
    names = ["abc", "a$b", "a.b", "a_b", "a" * 120, "a" * 121, "雪", "ok-23"]
    actual = [exposed_name("calc", name) for name in names]
    assert actual[0] == "mcp__calc__abc"
    assert actual == [exposed_name("calc", name) for name in names]
    assert len(set(actual)) == len(names)
    assert all(len(n) <= 64 and n.isascii() for n in actual)
    assert exposed_name("a", "b__c") != exposed_name("a__b", "c")


def item(name="hello", schema=None, **kw):
    return t.Tool(
        name=name,
        description="description",
        input_schema=schema if schema is not None else {"type": "object"},
        **kw,
    )


def page(*items, cursor=None):
    return t.ListToolsResult(tools=list(items), next_cursor=cursor)


def listing(*pages, tools=True):
    return SimpleNamespace(
        server_capabilities=SimpleNamespace(tools={} if tools else None),
        list_tools=AsyncMock(side_effect=pages),
    )


@pytest.mark.asyncio
async def test_pages_schema_and_limits(monkeypatch):
    c = Connection("calc", CFG, None, set())
    empty = listing(tools=False)
    assert not await catalog.discover(c, empty)
    empty.list_tools.assert_not_called()
    schema = {
        "type": "object",
        "properties": {"x": {"$ref": "#/$defs/positive"}},
        "$defs": {"positive": {"type": "integer", "minimum": 1}},
        "required": ["x"],
        "additionalProperties": False,
    }
    client = listing(page(item(schema=schema), cursor="n"), page(item("a.b")))
    first, second = await catalog.discover(c, client)
    assert second.original == "a.b" and first.tool.definition.parameters == schema
    assert first.tool.definition.description == "description"
    assert client.list_tools.call_args.kwargs["cursor"] == "n"
    with pytest.raises(ToolValidationError):
        first.tool.validator.validate({"x": 0})
    for pages, reason in [
        ([page(cursor="n"), page(cursor="n")], "Repeated"),
        ([page(item(), item())], "Duplicate"),
        ([page(item(schema={"type": "array"}))], "schema"),
        (
            [page(item(schema={"type": "object", "$ref": "https://example.com/s"}))],
            "schema",
        ),
        ([page(item(output_schema={"$ref": "https://example.com/s"}))], "schema"),
    ]:
        with pytest.raises(MCPError, match=reason):
            await catalog.discover(c, listing(*pages))
    for limit, reason in [
        ("MAX_PAGES", "page"),
        ("MAX_ITEM_BYTES", "metadata"),
        ("MAX_CATALOG_BYTES", "catalog"),
        ("MAX_TOOLS", "count"),
    ]:
        with monkeypatch.context() as mp:
            mp.setattr(catalog, limit, 1)
            with pytest.raises(MCPError, match=reason):
                await catalog.discover(c, listing(page(item(), item("b"), cursor="c")))


def txt(value):
    return t.TextContent(type="text", text=value)


def test_conversion():
    result = convert_result(
        t.CallToolResult(
            content=[
                txt("one"),
                txt("two"),
                t.ResourceLink(
                    name="read",
                    type="resource_link",
                    uri="file:///ref",
                    description="note",
                ),
                t.EmbeddedResource(
                    type="resource",
                    resource=t.TextResourceContents(uri="file:///a", text="embedded"),
                ),
                t.ImageContent(type="image", mime_type="image/png", data="QUJD"),
                t.AudioContent(type="audio", mime_type="audio/wav", data="QUJD"),
                t.EmbeddedResource(
                    type="resource",
                    resource=t.BlobResourceContents(uri="file:///b", blob="QUJD"),
                ),
            ],
            is_error=True,
        )
    )
    data = [b.text for b in result.content]
    assert result.is_error and data[:2] == ["one", "two"]
    assert "file:///ref" in data[2] and "note" in data[2] and "embedded" in data[3]
    assert "QUJD" not in str(data) and all("Unsupported" in x for x in data[4:])
    for raw in ['{"result": 11}', "11"]:
        single = convert_result(
            t.CallToolResult(content=[txt(raw)], structured_content={"result": 11})
        )
        assert len(single.content) == 1 and single.content[0].text == '{"result":11}'
    for result in [
        t.CallToolResult(content=[txt("x" * 100000)]),
        t.CallToolResult(content=[], structured_content={"x": "x" * 100000}),
        t.CallToolResult(content=[txt("a")] * 500),
    ]:
        bounded = convert_result(result)
        assert sum(len(x.text) for x in bounded.content) <= MAX_TEXT
        assert "truncated" in bounded.content[-1].text
    assert "secret" not in str(
        convert_result(t.CallToolResult(content=[txt("se"), txt("cret")]), {"secret"})
    )


@pytest.mark.asyncio
async def test_no_implicit_retry():
    c = Connection("calc", CFG, None, set())
    c.state = State.READY
    call = AsyncMock(return_value=t.InputRequiredResult.model_construct())
    c._client = SimpleNamespace(session=SimpleNamespace(call_tool=call))
    assert (await c.call("x", {})).details["error_code"] == "input_required"
    call.assert_awaited_once_with("x", {}, allow_input_required=True)
    from mcp.shared.exceptions import MCPError as RPCError
    from mcp_types import HEADER_MISMATCH

    call.side_effect = RPCError(HEADER_MISMATCH, "private error")
    with pytest.raises(ToolUncertainError):
        await c.call("x", {})
    assert call.await_count == 2 and not c.available() and "private" not in c.error
