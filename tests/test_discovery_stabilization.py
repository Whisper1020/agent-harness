from dataclasses import replace

import pytest

from agent_harness.llm.adapters import openai_completions as chat
from tests.test_agent_runtime import batch, setup
from tests.test_exposure_wire import agent, model
from tests.test_model_stream import harness as harness
from tests.test_tool_exposure import DEFER, configure, data, end, item, names, search

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("choice", ["auto", "none", {"type": "required"}])
async def test_unavailable_choice(choice):
    a, c = setup([end()], tools=[replace(DEFER, available=lambda: False)])
    configure(a, choice)
    r = await a.run("go")
    if isinstance(choice, dict):
        assert r.stop_reason == "configuration_error" and not c.contexts
    else:
        assert r.completed and not names(c.contexts[0])


@pytest.mark.parametrize("drop", ["tools", "tool_choice"])
async def test_required_survives_adapter_filtering(harness, monkeypatch, drop):
    client, requests, _, _ = harness
    original = chat._request

    def filtered(*args):
        payload = original(*args)
        payload.pop(drop)
        return payload

    monkeypatch.setattr(chat, "_request", filtered)
    a = agent(client, model)
    configure(a, {"type": "required"})
    r = await a.run("test")
    assert not requests and r.stop_reason == "configuration_error"


async def test_overlapping_sources():
    tools = [external(server, "search_issues") for server in ("github", "github-team")]
    a, c = setup([batch(search(query="github-team search issues")), end()], tools=tools)
    await a.run("query")
    assert names(c.contexts[1]) == ["search_tools", "mcp__github-team__search_issues"]


def external(server, name):
    return replace(
        item(f"mcp__{server}__{name}", name.replace("_", " ")),
        source="mcp",
        server_name=server,
        original_name=name,
    )


@pytest.mark.parametrize(
    "query,expected",
    [
        ("github search issues", ["mcp__github__search_issues"]),
        ("github nonexistent", []),
        ("mcp__github__get_issue", ["mcp__github__get_issue"]),
        ("search_issues", ["mcp__github__search_issues", "mcp__work__search_issues"]),
        ("github get issue", ["mcp__github__get_issue"]),
        (
            "github",
            [
                "mcp__github__archive_repository",
                "mcp__github__delete_branch",
                "mcp__github__get_issue",
                "mcp__github__search_issues",
            ],
        ),
    ],
)
async def test_scoped_discovery(query, expected):
    tools = [
        external("github", n)
        for n in ("search_issues", "get_issue", "archive_repository", "delete_branch")
    ]
    tools.append(external("work", "search_issues"))
    a, c = setup([batch(search(query=query)), end()], tools=tools)
    r = await a.run("query")
    assert [x["name"] for x in data(r)["scheduled_tools"]] == expected
    assert names(c.contexts[1]) == ["search_tools", *expected]
