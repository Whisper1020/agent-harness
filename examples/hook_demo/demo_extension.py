from agent_harness.core.messages import SystemMessage, TextBlock
from agent_harness.hooks import (
    BeforeCompactionResult,
    BeforeRunResult,
    BeforeToolCallResult,
    RunDecision,
    ToolCallDecision,
    TransformContextResult,
)


async def guard(event, ctx):
    if event.tool_name not in {"write", "edit"}:
        return None
    target = (ctx.cwd / event.arguments["path"]).resolve()
    if target == (ctx.cwd / "protected.txt").resolve():
        return BeforeToolCallResult(ToolCallDecision.BLOCK, "Protected file")
    return BeforeToolCallResult(ToolCallDecision.REQUIRE_APPROVAL, "Review file change")


def setup(api):
    def check(event, ctx):
        if event.prompt == "reject":
            return BeforeRunResult(RunDecision.BLOCK, "Rejected demo task")

    def inject(event, ctx):
        hint = SystemMessage(content=[TextBlock(text="Explain file changes briefly.")])
        return TransformContextResult([hint, *event.messages])

    def observe(event, ctx):
        if event.message:
            print(
                "Observed",
                event.tool_name,
                "error" if event.message.message.is_error else "success",
            )

    api.register_hook("before_run", check)
    api.register_hook("before_tool_call", guard)
    api.register_hook("transform_context", inject)
    api.register_hook(
        "before_compaction",
        lambda event, ctx: BeforeCompactionResult("Preserve unresolved test failures."),
    )
    api.on_event("tool_call_end", observe)
