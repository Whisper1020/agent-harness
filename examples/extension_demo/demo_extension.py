from agent_harness.extensions import ExtensionAPI
from agent_harness.tools import tool


@tool
def word_count(text: str) -> int:
    """Count whitespace-separated words."""
    return len(text.split())


def setup(api: ExtensionAPI):
    results = []

    def observe(event, ctx):
        if event.tool_name == "word_count":
            results.append(event.status)

    def status(argument, ctx):
        return f"{ctx.model} tools={ctx.active_tools} word_count={results}"

    api.register_tool(word_count)
    api.on_event("tool_call_end", observe)
    api.register_command("ext-status", status, "Show word count events")
    api.on_dispose(results.clear)
