"""One command vocabulary shared by terminal input and BottomPane selections."""

import json
from dataclasses import dataclass

from agent_harness.mcp import MCPError

LISTS = {"/resources": "resources", "/templates": "templates", "/prompts": "prompts"}
ACTIONS = {
    "connect",
    "disconnect",
    "reconnect",
    "refresh",
    "enable",
    "disable",
    "tools",
}


@dataclass(frozen=True)
class Request:
    action: str
    server: str = ""
    key: str = ""
    raw: str = ""
    revision: tuple | None = None


def parse(name, arg):
    if name in LISTS:
        parts = arg.split(maxsplit=2)
        return Request(LISTS[name], *parts)
    if name == "/mcp" and " " in arg:
        action, server, *rest = arg.split(maxsplit=2)
        if action in ACTIONS and (bool(rest) == (action in {"enable", "disable"})):
            return Request(action, server, *rest)
        raise MCPError(
            "Usage: /mcp connect|disconnect|reconnect|refresh|tools SERVER or /mcp enable|disable SERVER TOOL"
        )
    return None


def arguments(raw):
    try:
        value = json.loads(raw or "{}")
        if not isinstance(value, dict):
            raise ValueError
        return value
    except (ValueError, RecursionError):
        raise MCPError('Expected JSON arguments, e.g. {"language":"Python"}.') from None


def label(row):
    fields = ", ".join(
        p.name
        + ("*" if p.required else "")
        + (" " + p.description if p.description else "")
        for p in row.arguments
    )
    return "  ".join(
        x
        for x in (
            row.key,
            fields,
            row.title or row.name,
            row.mime_type,
            row.description,
            "unsupported" if row.unsupported else "",
        )
        if x
    )


async def execute(dispatch, request, notify):
    suite = dispatch.suite
    m = getattr(suite, "mcp", None)
    if not m:
        raise MCPError("No MCP servers.")
    m.bind(dispatch.agent, suite)
    op, s, key = request.action, request.server, request.key
    opts = dict(revision=request.revision)
    if not s:
        return m.describe() + "\nChoose SERVER, then SERVER KEY [JSON]. * required."
    if op in ACTIONS:
        if op in ("enable", "disable"):
            await m.set_tool(s, key, op == "enable", **opts)
        elif op == "refresh":
            await m.refresh(s, notify=notify, **opts)
        elif op != "tools":
            await getattr(m, op)(s, **opts)
        return m.describe(s)
    opts["notify"] = notify
    if not key:
        return await {
            "resources": m.list_resources,
            "templates": m.list_resource_templates,
            "prompts": m.list_prompts,
        }[op](s, **opts)
    if op == "prompts":
        return await m.get_prompt(s, key, arguments(request.raw), **opts)
    if op == "templates":
        key = m.expand_template(s, key, arguments(request.raw))
    elif request.raw:
        raise MCPError("Usage: /resources SERVER URI")
    return await m.read_resource(s, key, **opts)
