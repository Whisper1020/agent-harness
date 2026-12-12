from dataclasses import dataclass
from typing import Protocol

from agent_harness.core.messages import ToolCallBlock

from .context import ToolContext
from .validation import ValidatedArguments


@dataclass(frozen=True, slots=True)
class PermissionDecision:
    allowed: bool
    reason: str | None = None
    approved_state: tuple | None = None
    public_reason: str | None = None
    user_approved: bool = False


class PermissionPolicy(Protocol):
    async def check(
        self,
        tool_call: ToolCallBlock,
        validated_args: ValidatedArguments,
        context: ToolContext,
    ) -> PermissionDecision: ...
