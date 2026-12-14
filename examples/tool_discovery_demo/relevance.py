"""Small offline relevance benchmark using only synthetic public tool metadata."""

import json
from statistics import median
from time import perf_counter

from agent_harness.tools.registry import CatalogItem
from agent_harness.tools.search import rank

PROJECT = (
    "archive_repository",
    "check_branch",
    "create_repository",
    "delete_branch",
    "get_user",
    "search_issues",
    "get_issue",
    "list_issues",
    "create_issue",
    "search_commits",
    "get_workflow",
    "list_workflows",
)
SERVICES = {
    "github": PROJECT,
    "github-team": PROJECT,
    "gitlab": PROJECT,
    "drive": ("search_files", "list_files", "get_file", "share_file", "create_folder"),
    "calendar": ("list_events", "get_event", "create_event", "search_events"),
    "notes": ("find_pages", "list_databases", "create_page", "read_page"),
}
CASES = {
    "github search issues": {"github/search_issues"},
    "github nonexistent": set(),
    "github-team search issues": {"github-team/search_issues"},
    "gitlab check branch": {"gitlab/check_branch"},
    "mcp__github__get_issue": {"github/get_issue"},
    "search_issues": {
        f"{s}/search_issues" for s in ("github", "github-team", "gitlab")
    },
    "github delete branch": {"github/delete_branch"},
    "github get issue": {"github/get_issue"},
    "notes knowledge documentation": {"notes/find_pages"},
    "calendar list events": {"calendar/list_events"},
    "calendar nonexistent": set(),
    "drive share file": {"drive/share_file"},
    "search commits": {
        f"{s}/search_commits" for s in ("github", "github-team", "gitlab")
    },
    "drive fulltext": {"drive/search_files"},
    "extension bonus": {"extension/add_bonus"},
    "calendar reschedule": set(),
    "github 查询工单": {"github/search_issues"},
}


def directory():
    descriptions = {
        "search_files": "Fulltext lookup for indexed files.",
        "find_pages": "Find documentation in the knowledge base.",
    }
    for server, actions in SERVICES.items():
        for name in actions:
            yield CatalogItem(
                f"mcp__{server}__{name}",
                name,
                descriptions.get(name, name.replace("_", " ")),
                "mcp",
                server,
                "deferred",
                True,
                "demo",
            )
    for name in ("add_bonus", "estimate_total", "convert_units"):
        yield CatalogItem(
            name,
            name,
            name.replace("_", " "),
            "extension",
            None,
            "deferred",
            True,
            "demo",
        )


def evaluate(search=rank):
    items = tuple(directory())
    correct = extra = missed = exact = 0
    details = []
    for query, expected in CASES.items():
        hits = search(items, query, 5)
        actual = {f"{i.server_name or i.source}/{i.original_name}" for i in hits}
        correct += len(actual & expected)
        extra += len(actual - expected)
        missed += len(expected - actual)
        exact += int(actual == expected)
        details.append(
            dict(query=query, expected=sorted(expected), actual=sorted(actual))
        )
    timings = []
    for _ in range(5):
        start = perf_counter()
        for query in CASES:
            search(items, query, 5)
        timings.append((perf_counter() - start) * 1000 / len(CASES))
    return dict(
        tools=len(items),
        queries=len(CASES),
        exact=exact,
        correct=correct,
        extra=extra,
        missed=missed,
        mean_query_ms=round(median(timings), 3),
        details=details,
    )


if __name__ == "__main__":
    print(json.dumps(evaluate(), ensure_ascii=False, indent=2))
