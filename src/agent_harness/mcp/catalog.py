"""Bounded, atomic discovery per connection."""

from dataclasses import dataclass

from jsonschema import Draft202012Validator

from agent_harness.tools import Tool

from .adapter import adapt
from .config import MCPError

MAX_PAGES = 32
MAX_TOOLS = 256
MAX_ITEM_BYTES = 64 * 1024
MAX_CATALOG_BYTES = 1024 * 1024


@dataclass(frozen=True)
class Entry:
    server: str
    original: str
    tool: Tool
    enabled: bool
    output_schema: dict | None
    annotations: dict | None

    @property
    def name(self):
        return self.tool.definition.name


def check_output(schema):
    if schema is None:
        return
    Draft202012Validator.check_schema(schema)
    # Keep the SDK's output validator on the same single-document dialect.
    pending = [schema]
    while pending:
        node = pending.pop()
        if isinstance(node, list):
            pending.extend(node)
        if isinstance(node, dict):
            if (
                "$dynamicRef" in node
                or not node.get("$ref", "#").startswith("#")
                or node.get("$schema", Draft202012Validator.META_SCHEMA["$id"]).rstrip(
                    "#"
                )
                != Draft202012Validator.META_SCHEMA["$id"]
            ):
                raise MCPError("Unsupported MCP output schema.")
            pending.extend(node.values())


async def discover(connection, client):
    if client.server_capabilities.tools is None:
        return ()
    entries = {}
    for item in await collect(connection, client.list_tools, "tools"):
        try:
            check_output(item.output_schema)
            tool = adapt(connection, item)
        except Exception:
            raise MCPError("Invalid or unsupported MCP tool schema.") from None
        key = tool.definition.name
        if key in entries:
            raise MCPError("Duplicate MCP tool name.")
        entries[key] = Entry(
            connection.name,
            item.name,
            tool,
            connection.config.includes(item.name),
            item.output_schema,
            item.annotations.model_dump() if item.annotations else None,
        )
    return tuple(entries.values())


async def collect(connection, method, field):
    seen = set()
    entries = []
    total = 0
    cursor = None
    for _ in range(MAX_PAGES):
        page = await method(cursor=cursor)
        total += len(page.model_dump_json(exclude_unset=True).encode())
        if total > MAX_CATALOG_BYTES:
            raise MCPError("MCP catalog byte limit exceeded.")
        for item in getattr(page, field):
            if len(entries) >= MAX_TOOLS:
                raise MCPError("MCP item count limit exceeded.")
            raw = item.model_dump_json(exclude_unset=True)
            if len(raw.encode()) > MAX_ITEM_BYTES:
                raise MCPError("MCP metadata byte limit exceeded.")
            if any(key and key in raw for key in connection.secrets):
                raise MCPError("MCP metadata contains a credential.")
            if not item.name or not item.name.isprintable() or len(item.name) > 1024:
                raise MCPError("Invalid MCP item name.")
            entries.append(item)
        cursor = page.next_cursor
        if cursor is None:
            return entries
        if cursor in seen:
            raise MCPError("Repeated MCP cursor.")
        seen.add(cursor)
    raise MCPError("MCP page limit exceeded.")
