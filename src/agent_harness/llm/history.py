from collections.abc import Iterable

from agent_harness.core.messages import (
    AssistantMessage,
    Message,
    ToolCallBlock,
    ToolResultMessage,
)

from .errors import ModelProtocolError


def validate_tool_history(messages: Iterable[Message]) -> set[str]:
    seen = set()
    pending = {}
    for message in messages:
        if isinstance(message, ToolResultMessage):
            if pending.pop(message.tool_call_id, None) != message.tool_name:
                raise ModelProtocolError("unmatched, duplicate or misnamed tool result")
        elif pending:
            raise ModelProtocolError("expected results for preceding tool calls")
        elif isinstance(message, AssistantMessage):
            for block in message.content:
                if isinstance(block, ToolCallBlock):
                    if (
                        not block.id.strip()
                        or not block.name.strip()
                        or block.id in seen
                    ):
                        raise ModelProtocolError(
                            "empty tool identity or duplicate call ID"
                        )
                    seen.add(block.id)
                    pending[block.id] = block.name
    if pending:
        raise ModelProtocolError("missing results for preceding tool calls")
    return seen
