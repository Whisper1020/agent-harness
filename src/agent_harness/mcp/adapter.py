"""Convert SDK objects at the edge. Only Harness tools and text leave this layer."""

import hashlib
import json
import re
from dataclasses import replace

from agent_harness.core.messages import TextBlock
from agent_harness.tools import Tool, ToolResult

MAX_TEXT = 32768
TRUNCATION = "\n[MCP result truncated]"


def exposed_name(server, original):
    raw = f"mcp__{server}__{original}"
    slug = re.sub("[^a-zA-Z0-9_-]", "_", raw)
    if (
        raw == slug
        and len(raw) <= 64
        and "__" not in server
        and not server.endswith("_")
    ):
        return raw
    suffix = hashlib.sha256(f"{server}\0{original}".encode()).hexdigest()[:16]
    return f"{slug[:46]}__{suffix}"


def adapt(connection, item):
    async def invoke(**arguments):
        if not connection.current(bound) or connection.blocked:
            return ToolResult(
                content=[TextBlock(text="MCP unavailable or stale. Call not sent.")],
                is_error=True,
                details={"error_code": "not_executed"},
            )
        return await connection.call(item.name, arguments)

    tool = Tool.from_schema(
        name=exposed_name(connection.name, item.name),
        description=item.description or "",
        parameters=item.input_schema,
        handler=invoke,
    )
    bound = replace(
        tool,
        exposure=connection.config.exposure,
        source="mcp",
        server_name=connection.name,
        original_name=item.name,
        external_source=f"MCP {connection.name} / {json.dumps(item.name, ensure_ascii=True)}",
        available=lambda: connection.current(bound),
    )
    return bound


def _blocks(result):
    structured = "structured_content" in result.model_fields_set
    value = result.structured_content
    texts = [c.text for c in result.content if c.type == "text"]
    duplicate = False
    if structured and len(texts) == 1:
        try:
            parsed = json.loads(texts[0])
        except (ValueError, RecursionError):
            parsed = texts[0]
        duplicate = parsed == value or (
            isinstance(value, dict) and value == {"result": parsed}
        )
    for block in result.content:
        if block.type == "text":
            if not duplicate:
                yield block.text
        elif block.type == "resource_link":
            yield f"Resource link: {block.name} {block.uri} {block.description or ''}".strip()
        elif block.type == "resource":
            r = block.resource
            if hasattr(r, "text"):
                yield f"{r.uri}\n{r.text}"
            else:
                yield "[Unsupported MCP binary resource omitted]"
        else:
            yield f"[Unsupported MCP {block.type} content omitted]"
    if structured:
        yield json.dumps(
            value, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        )


def convert_result(result, secrets=()):
    details = {"source": "mcp"}
    if result.is_error:
        details["error_code"] = "execution_error"
    parts = []
    remaining = MAX_TEXT
    for block in _blocks(result):
        if not block:
            continue
        if len(block) + 1 > remaining or len(parts) >= 256:
            # The marker must fit even if the previous block filled the budget.
            while remaining < len(TRUNCATION) + 1 and parts:
                previous = parts.pop()
                remaining += len(previous) + 1
                block = previous + block[: len(TRUNCATION)]
            parts.append(block[: max(0, remaining - len(TRUNCATION) - 1)] + TRUNCATION)
            details["truncated"] = True
            break
        remaining -= len(block) + 1
        parts.append(block)
    if not parts:
        parts = [
            "MCP tool reported an error." if result.is_error else "(empty MCP result)"
        ]
    if any(
        key and (key in "".join(parts) or key in "\n".join(parts)) for key in secrets
    ):
        parts = ["[MCP result withheld: configured credential]"]
        details["redacted"] = True
    return ToolResult(
        content=[TextBlock(text=t) for t in parts],
        details=details,
        is_error=result.is_error,
    )
