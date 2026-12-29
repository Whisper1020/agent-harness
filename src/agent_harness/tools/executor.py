import asyncio
from copy import deepcopy
from dataclasses import replace
from math import isfinite

from agent_harness.core.messages import TextBlock, ToolCallBlock
from agent_harness.hooks import ToolCallDecision

from .context import ToolContext
from .errors import ToolExecutionError, ToolTimeoutError, ToolValidationError
from .permissions import PermissionDecision, PermissionPolicy
from .registry import ActiveToolSet
from .result import ToolResult, normalize_result
from .validation import argument_snapshot


def _failure(code: str, message: str) -> ToolResult:
    return ToolResult(
        content=[TextBlock(text=message)], details={"error_code": code}, is_error=True
    )


class ToolExecutor:
    def __init__(self, permission_policy: PermissionPolicy | None = None):
        self.permission_policy = permission_policy

    async def execute(
        self,
        tool_call: ToolCallBlock,
        active_tools: ActiveToolSet,
        context: ToolContext,
        *,
        timeout: float | None = None,
        before_tool=None,
    ) -> ToolResult:
        if not isinstance(active_tools, ActiveToolSet):
            raise TypeError("Expected an ActiveToolSet snapshot.")
        if timeout is not None and (
            type(timeout) not in (int, float) or not isfinite(timeout) or timeout <= 0
        ):
            raise ValueError("timeout must be a finite positive number.")
        call = tool_call.model_copy(deep=True)
        if not active_tools.contains(call.name):
            return _failure("tool_not_available", "Tool is not enabled.")
        tool = active_tools.get(call.name)
        if tool.available and not tool.available():
            return _failure("not_executed", "Tool is disconnected. Call not sent.")
        if call.arguments is None:
            return _failure("invalid_json_arguments", "Expected a parsed JSON object.")
        if tool.context_name in call.arguments:
            return _failure("invalid_arguments", "A runtime parameter was supplied.")
        try:
            arguments = tool.validator.validate(call.arguments)
        except ToolValidationError as exc:
            return _failure("invalid_arguments", str(exc))
        task = asyncio.current_task()
        initial_cancellations = task.cancelling()
        forced = False
        if before_tool:
            control = await before_tool(call, argument_snapshot(arguments))
            if control is not None:
                if control.decision is ToolCallDecision.BLOCK:
                    return _failure(
                        "hook_blocked",
                        f"Tool not executed. Blocked by hook: {control.reason}",
                    )
                forced = True
                context = replace(context, required_approval=control.reason)
        if tool.external_source and self.permission_policy is None:
            return _failure(
                "permission_denied", "External tools require a permission policy."
            )
        from agent_harness.memory.tools import SearchMemory, WriteMemory
        from agent_harness.subagents.tools import DelegationTool

        from .search import SearchTool

        review = None
        if type(tool) is WriteMemory:
            review = await asyncio.to_thread(tool.review, arguments)
            if isinstance(review, ToolResult):
                return review
            forced = True

        context = replace(
            context,
            external_source=tool.external_source,
            call_id=call.id,
            delegation=type(tool) is DelegationTool,
            internal_search=type(tool) is SearchTool,
            memory_review=review,
            memory_search=type(tool) is SearchMemory,
            memory_confirmed=False,
            required_approval=context.required_approval
            or ("Confirm long-term memory write" if review else None),
        )
        if self.permission_policy is not None:
            try:
                decision = await self.permission_policy.check(
                    call, deepcopy(arguments), deepcopy(context)
                )
            except Exception:
                raise ToolExecutionError("Permission policy failed.") from None
            if task.cancelling() > initial_cancellations:
                raise asyncio.CancelledError
            if (
                not isinstance(decision, PermissionDecision)
                or type(decision.allowed) is not bool
                or (
                    decision.reason is not None and not isinstance(decision.reason, str)
                )
            ):
                raise ToolExecutionError("Invalid permission decision.")
            if not decision.allowed:
                return _failure(
                    "permission_denied",
                    decision.public_reason or "Permission denied for this operation.",
                )
            context = replace(
                context,
                approved_state=decision.approved_state,
                memory_confirmed=bool(review and decision.user_approved is True),
            )

        if forced and (
            self.permission_policy is None or decision.user_approved is not True
        ):
            return _failure(
                "permission_denied",
                "Memory write requires confirmation."
                if review
                else "Hook requires explicit user approval. No confirmation received.",
            )
        if tool.available and not tool.available():
            return _failure(
                "not_executed", "Tool disconnected during approval. Call not sent."
            )
        deadline = asyncio.timeout(timeout)
        if context.on_handler_start:
            context.on_handler_start()
        try:
            async with deadline:
                value = await tool.handler(arguments, context)
        except TimeoutError:
            if deadline.expired():
                raise ToolTimeoutError("Tool deadline expired.") from None
            raise
        if task.cancelling() > initial_cancellations:
            raise asyncio.CancelledError
        if deadline.expired():
            raise ToolTimeoutError("Tool deadline expired.")
        result = normalize_result(value)
        if result.details and type(tool) is not SearchMemory:
            from agent_harness.memory.context import META

            result.details.pop(META, None)
        return result
