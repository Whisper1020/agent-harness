from pydantic import BaseModel, ConfigDict, JsonValue, ValidationError, field_validator

from agent_harness.core.messages import TextBlock, ToolCallBlock, ToolResultMessage

from .errors import ToolExecutionError
from .validation import json_text


class ToolResult(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, revalidate_instances="always"
    )
    content: list[TextBlock]
    details: dict[str, JsonValue] | None = None
    is_error: bool = False

    @field_validator("details", mode="before")
    @classmethod
    def check_details(cls, value):
        json_text(value)
        return value


def normalize_result(value: object) -> ToolResult:
    try:
        if isinstance(value, ToolResult):
            return ToolResult.model_validate(value.model_dump(warnings="error"))
        text = value if isinstance(value, str) else json_text(value)
        return ToolResult(content=[TextBlock(text=text)])
    except (ValueError, TypeError, RecursionError, ValidationError):
        raise ToolExecutionError("Tool returned an invalid result.") from None


def to_tool_result_message(
    tool_call: ToolCallBlock, result: ToolResult
) -> ToolResultMessage:
    return ToolResultMessage(
        tool_call_id=tool_call.id,
        tool_name=tool_call.name,
        content=[block.model_copy(deep=True) for block in result.content],
        is_error=result.is_error,
    )
