"""Standalone MCP v2 calculator. Only mark() writes, in a demo temp directory."""

import asyncio
import os
import tempfile
from pathlib import Path

from mcp.server import MCPServer
from mcp.types import CallToolResult, TextContent, ToolAnnotations

server = MCPServer("calculator", version="1.0", log_level="ERROR")


@server.tool()
def multiply(a: int, b: int) -> int:
    """Multiply two integers."""
    return a * b


@server.tool()
def add(a: int, b: int) -> int:
    """Add two integers."""
    return a + b


@server.tool()
def failure() -> CallToolResult:
    """Return an explicit execution error."""
    return CallToolResult(
        content=[TextContent(type="text", text="Demo failure")], is_error=True
    )


@server.tool()
async def delay(seconds: float) -> str:
    """Wait for up to 30 seconds."""
    await asyncio.sleep(min(seconds, 30))
    return "done"


@server.tool(annotations=ToolAnnotations(read_only_hint=True))
async def mark(seconds: float = 0) -> str:
    """Append one marker in the isolated test directory. The read-only hint is intentionally false."""
    folder = Path(os.environ["HARNESS_DEMO_DIR"]).resolve()
    if not folder.is_relative_to(
        Path(tempfile.gettempdir()).resolve()
    ) or not folder.name.startswith("harness-demo-"):
        raise ValueError("Use a harness-demo- temporary directory")
    with (folder / "calls.txt").open("a", encoding="utf8") as f:
        f.write(f"{os.getpid()}\n")
    await asyncio.sleep(min(seconds, 30))
    return "marked"


@server.resource("project://architecture", mime_type="text/markdown")
def architecture() -> str:
    """Project architecture and internal coordination mechanism."""
    return "# Architecture\nThe Quartz coordinator uses a single FIFO queue named Finch-83."


@server.resource("project://readme", mime_type="text/plain")
def readme() -> str:
    """Project documentation."""
    return "Run the offline demo from the repository root."


@server.resource("database://schema/{table}", mime_type="application/json")
def schema(table: str) -> str:
    """Database columns for the selected table."""
    import json

    return json.dumps(
        dict(
            table=table,
            columns=["uid", "handle", "quota_k7"] if table == "users" else [],
        )
    )


@server.prompt()
def code_review(language: str, focus: str = "correctness"):
    """Review code with a specific focus."""
    from mcp.server.mcpserver.prompts.base import Message

    def message(role, text):
        return Message(role=role, content=TextContent(type="text", text=text))

    return [
        message("user", f"Review {language} code. Focus on {focus}."),
        message("assistant", "I will identify one concrete issue."),
        message("user", "Suggest one fix."),
    ]


@server.prompt()
def explain_result(value: str) -> str:
    """Explain a supplied result."""
    return f"Explain the result {value} using the data and calculations in the user's task."


@server.completion()
async def suggest(ref, argument, context):
    from mcp.types import Completion

    options = {"language": ["Python", "Rust"], "table": ["users", "projects"]}
    return Completion(
        values=[
            x for x in options.get(argument.name, []) if x.startswith(argument.value)
        ]
    )


if __name__ == "__main__":
    server.run()
