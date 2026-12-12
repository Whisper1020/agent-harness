"""Provider-independent message and content types."""

from datetime import UTC, datetime
from math import isfinite
from typing import Annotated, Literal, Self
from uuid import uuid4

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    NonNegativeInt,
    TypeAdapter,
    field_validator,
    model_validator,
)


class BaseMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(default_factory=lambda: str(uuid4()))
    timestamp: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))


class TextBlock(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["text"] = "text"
    text: str


def _finite_json(value):
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
        elif isinstance(item, float) and not isfinite(item):
            raise ValueError("JSON must contain only finite numbers")
    return value


class ToolCallBlock(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    type: Literal["tool_call"] = "tool_call"
    id: str
    name: str
    arguments: dict[str, JsonValue] | None
    raw_arguments: str | None = None

    _finite = field_validator("arguments")(_finite_json)

    @model_validator(mode="after")
    def require_raw_arguments_on_failure(self) -> Self:
        if self.arguments is None and self.raw_arguments is None:
            raise ValueError("raw_arguments is required when arguments is None")
        return self


class Usage(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    input_tokens: NonNegativeInt | None = None
    output_tokens: NonNegativeInt | None = None


StopReason = Literal["stop", "tool_calls", "length", "content_filter", "unknown"]

AssistantContent = Annotated[TextBlock | ToolCallBlock, Field(discriminator="type")]


class SystemMessage(BaseMessage):
    role: Literal["system"] = "system"
    content: list[TextBlock]


class UserMessage(BaseMessage):
    role: Literal["user"] = "user"
    content: list[TextBlock]


class ProviderMessageData(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: str
    protocol: str
    model: str
    endpoint: str
    prefix_digest: str
    items: list[dict[str, JsonValue]] = Field(repr=False)

    _finite = field_validator("items")(_finite_json)


class AssistantMessage(BaseMessage):
    provider_data: ProviderMessageData | None = Field(default=None, repr=False)
    role: Literal["assistant"] = "assistant"
    content: list[AssistantContent]
    model: str | None = None
    provider: str | None = None
    usage: Usage | None = None
    stop_reason: StopReason = "unknown"


class ToolResultMessage(BaseMessage):
    role: Literal["tool"] = "tool"
    tool_call_id: str
    tool_name: str
    content: list[TextBlock]
    is_error: bool = False


Message = Annotated[
    SystemMessage | UserMessage | AssistantMessage | ToolResultMessage,
    Field(discriminator="role"),
]

message_adapter = TypeAdapter(Message)
