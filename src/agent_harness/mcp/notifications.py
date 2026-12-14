"""Only invalidate. The application publishes definitions at an idle boundary."""

import asyncio


async def legacy(server, message):
    from mcp import types as t

    for cls, kind in (
        (t.ToolListChangedNotification, "tools"),
        (t.ResourceListChangedNotification, "resources"),
        (t.PromptListChangedNotification, "prompts"),
    ):
        if isinstance(message, cls):
            server.invalidate(kind)


async def watch(server):
    from mcp.client.subscriptions import (
        PromptsListChanged,
        ResourcesListChanged,
        ToolsListChanged,
    )

    events = {
        ToolsListChanged: "tools",
        ResourcesListChanged: "resources",
        PromptsListChanged: "prompts",
    }
    try:
        async with asyncio.timeout(server.config.startup_timeout_sec) as timer:
            async with server.client.listen(
                tools_list_changed="tools" in server.capabilities,
                resources_list_changed=server.config.resources_enabled
                and "resources" in server.capabilities,
                prompts_list_changed=server.config.prompts_enabled
                and "prompts" in server.capabilities,
            ) as stream:
                timer.reschedule(None)
                server.watch = (
                    ", ".join(
                        k
                        for k in events.values()
                        if getattr(stream.honored, k + "_list_changed", False)
                    )
                    or "unsupported"
                )
                async for event in stream:
                    if type(event) in events:
                        server.invalidate(events[type(event)])
    except Exception:
        # A lost stream is not a reason to retry or tear down other capabilities.
        pass
    finally:
        server.watch = "lost"
